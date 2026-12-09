#include "control.h"

#include <limits.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_adc/adc_oneshot.h"
#include "esp_app_desc.h"
#include "esp_chip_info.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_private/esp_gpio_reserve.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "sdkconfig.h"
#include "soc/soc_caps.h"
#include "soc/uart_pins.h"

#define CONTROL_UART UART_NUM_0
#define CONTROL_BAUD 115200
#define LINE_CAPACITY 16384
#define RX_IDLE_TIMEOUT_MS 1500
#define OWNER_CAPACITY 24

static char owners[SOC_GPIO_PIN_COUNT][OWNER_CAPACITY];
static cJSON *resource_configs[SOC_GPIO_PIN_COUNT];
static const char *protected_pins[SOC_GPIO_PIN_COUNT];
static char rx_line[LINE_CAPACITY];
static char tx_line[LINE_CAPACITY];
static unsigned received_frames, accepted_frames, rejected_frames, framing_errors;
static uint64_t received_bytes, transmitted_bytes;
static char boot_id[17];

int field(const cJSON *req, const char *key, int fallback)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(req, key);
    if (!item) {
        return fallback;
    }
    if (!cJSON_IsNumber(item) || item->valuedouble < INT_MIN ||
        item->valuedouble > INT_MAX || item->valuedouble != (double)item->valueint) {
        return INT_MIN;
    }
    return item->valueint;
}

bool flag(const cJSON *req, const char *key, bool fallback)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(req, key);
    return cJSON_IsBool(item) ? cJSON_IsTrue(item) : fallback;
}

const char *string(const cJSON *req, const char *key, const char *fallback)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(req, key);
    if (!item) {
        return fallback;
    }
    return cJSON_IsString(item) ? item->valuestring : "";
}

void fail(cJSON *out, const char *code, const char *message)
{
    cJSON_SetBoolValue(cJSON_GetObjectItemCaseSensitive(out, "ok"), false);
    cJSON_DeleteItemFromObjectCaseSensitive(out, "code");
    cJSON_DeleteItemFromObjectCaseSensitive(out, "error");
    cJSON_AddStringToObject(out, "code", code);
    cJSON_AddStringToObject(out, "error", message);
}

bool check(cJSON *out, esp_err_t error)
{
    if (error == ESP_OK) {
        return true;
    }
    fail(out, esp_err_to_name(error), esp_err_to_name(error));
    return false;
}

static bool check_pin_set(cJSON *out, const char *owner, const int *pins, size_t count, bool allow_owned)
{
    uint64_t requested = 0;
    if (!owner || !owner[0] || strlen(owner) >= OWNER_CAPACITY) {
        fail(out, "invalid_owner", "The resource owner is invalid.");
        return false;
    }
    for (size_t i = 0; i < count; ++i) {
        int pin = pins[i];
        if (pin == -1) {
            continue;
        }
        if (pin < 0 || pin >= SOC_GPIO_PIN_COUNT || !GPIO_IS_VALID_GPIO(pin)) {
            fail(out, "invalid_pin", "GPIO is outside the chip's usable range.");
            return false;
        }
        const uint64_t mask = UINT64_C(1) << pin;
        const char *reason = protected_pins[pin];
        const bool busy = owners[pin][0] && (!allow_owned || strcmp(owner, owners[pin]) != 0);
        if (reason || busy || requested & mask) {
            char message[96];
            const char *occupied = reason ? reason : (owners[pin][0] ? owners[pin] : owner);
            snprintf(message, sizeof(message), "GPIO%d is already assigned to %s.", pin, occupied);
            fail(out, reason ? "reserved_pin" : "pin_conflict", message);
            cJSON_AddNumberToObject(out, "pin", pin);
            cJSON_AddStringToObject(out, "owner", occupied);
            return false;
        }
        requested |= mask;
    }
    return true;
}

bool claim(cJSON *out, const char *owner, const int *pins, size_t count)
{
    if (!check_pin_set(out, owner, pins, count, false)) {
        return false;
    }
    for (size_t i = 0; i < count; ++i) {
        if (pins[i] >= 0) {
            strcpy(owners[pins[i]], owner);
        }
    }
    return true;
}

void unclaim(const char *owner)
{
    for (int pin = 0; pin < SOC_GPIO_PIN_COUNT; ++pin) {
        if (strcmp(owners[pin], owner) == 0 && owners[pin][0]) {
            cJSON_Delete(resource_configs[pin]);
            resource_configs[pin] = NULL;
            gpio_reset_pin(pin);
            gpio_od_disable(pin);
            gpio_set_pull_mode(pin, GPIO_FLOATING);
            owners[pin][0] = '\0';
        }
    }
}

static int hex_nibble(char ch)
{
    if (ch >= '0' && ch <= '9') {
        return ch - '0';
    }
    if (ch >= 'a' && ch <= 'f') {
        return ch - 'a' + 10;
    }
    if (ch >= 'A' && ch <= 'F') {
        return ch - 'A' + 10;
    }
    return -1;
}

int read_hex(const cJSON *req, const char *key, uint8_t *data, size_t capacity)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(req, key);
    if (!item) {
        return 0;
    }
    if (!cJSON_IsString(item)) {
        return -1;
    }
    const char *hex = item->valuestring;
    size_t length = strlen(hex);
    if (length % 2 || length / 2 > capacity) {
        return -1;
    }
    for (size_t i = 0; i < length; i += 2) {
        int high = hex_nibble(hex[i]);
        int low = hex_nibble(hex[i + 1]);
        if (high < 0 || low < 0) {
            return -1;
        }
        data[i / 2] = (uint8_t)(high * 16 + low);
    }
    return (int)(length / 2);
}

void add_hex(cJSON *out, const char *key, const uint8_t *data, size_t len)
{
    static const char digits[] = "0123456789ABCDEF";
    char *hex = malloc(len * 2 + 1);
    if (!hex) {
        check(out, ESP_ERR_NO_MEM);
        return;
    }
    for (size_t i = 0; i < len; ++i) {
        hex[i * 2] = digits[data[i] >> 4];
        hex[i * 2 + 1] = digits[data[i] & 15];
    }
    hex[len * 2] = '\0';
    cJSON_AddStringToObject(out, key, hex);
    free(hex);
}

static void protect_system_pins(void)
{
    for (int pin = 0; pin < SOC_GPIO_PIN_COUNT; ++pin) {
        if (GPIO_IS_VALID_GPIO(pin) && esp_gpio_is_reserved(UINT64_C(1) << pin)) {
            protected_pins[pin] = "ESP-IDF system";
        }
    }
    protected_pins[U0TXD_GPIO_NUM] = "UART0 control";
    protected_pins[U0RXD_GPIO_NUM] = "UART0 control";
    protected_pins[35] = "BOOT / auto-reset";
#if CONFIG_P4_TOOL_PROTECT_STRAPS
    protected_pins[34] = "boot strap";
    protected_pins[36] = "boot strap";
#endif
#if CONFIG_P4_TOOL_PROTECT_USB_JTAG
    protected_pins[24] = "USB Serial/JTAG";
    protected_pins[25] = "USB Serial/JTAG";
#endif
#if CONFIG_P4_TOOL_PROTECT_EPD
    for (int pin = 2; pin <= 7; ++pin) {
        protected_pins[pin] = "on-board EPD";
    }
#endif
}

static void add_range(cJSON *out, const char *key, int first, int last)
{
    cJSON *list = cJSON_AddArrayToObject(out, key);
    for (int value = first; value <= last; ++value) {
        cJSON_AddItemToArray(list, cJSON_CreateNumber(value));
    }
}

static void capabilities(cJSON *out)
{
    cJSON *pins = cJSON_AddArrayToObject(out, "pins");
    cJSON *reserved = cJSON_AddArrayToObject(out, "reserved");
    cJSON *reasons = cJSON_AddObjectToObject(out, "reserved_reasons");
    cJSON *analog = cJSON_AddArrayToObject(out, "adc_pins");
    for (int pin = 0; pin < SOC_GPIO_PIN_COUNT; ++pin) {
        if (!GPIO_IS_VALID_GPIO(pin)) {
            continue;
        }
        const char *reason = protected_pins[pin];
        cJSON_AddItemToArray(reason ? reserved : pins, cJSON_CreateNumber(pin));
        if (reason) {
            char key[8];
            snprintf(key, sizeof(key), "%u", (unsigned)pin);
            cJSON_AddStringToObject(reasons, key, reason);
        } else {
            adc_unit_t unit;
            adc_channel_t channel;
            if (adc_oneshot_io_to_channel(pin, &unit, &channel) == ESP_OK &&
                channel < SOC_ADC_CHANNEL_NUM(unit)) {
                cJSON_AddItemToArray(analog, cJSON_CreateNumber(pin));
            }
        }
    }
    add_range(out, "uart_ports", 1, SOC_UART_NUM - 1);
    add_range(out, "ledc_channels", 0, SOC_LEDC_CHANNEL_NUM - 1);
    add_range(out, "mcpwm_channels", 0, 11);
    cJSON_AddBoolToObject(out, "pwm_measure", true);
    cJSON_AddNumberToObject(out, "control_baud", CONTROL_BAUD);
    cJSON_AddNumberToObject(out, "max_request_bytes", LINE_CAPACITY - 1);
    signals_caps(out);
    buses_caps(out);
    audio_caps(out);
}

static void state(cJSON *out)
{
    cJSON *pins = cJSON_AddObjectToObject(out, "pins");
    cJSON *resources = cJSON_AddObjectToObject(out, "resources");
    for (int pin = 0; pin < SOC_GPIO_PIN_COUNT; ++pin) {
        if (owners[pin][0]) {
            char key[8];
            snprintf(key, sizeof(key), "%u", (unsigned)pin);
            cJSON_AddStringToObject(pins, key, owners[pin]);
            if (resource_configs[pin]) {
                cJSON_AddItemToObject(resources, owners[pin], cJSON_Duplicate(resource_configs[pin], true));
            }
        }
    }
    audio_state(resources);
}

static int first_owned_pin(const char *owner)
{
    for (int pin = 0; pin < SOC_GPIO_PIN_COUNT; ++pin) {
        if (owners[pin][0] && strcmp(owners[pin], owner) == 0) {
            return pin;
        }
    }
    return -1;
}

static esp_err_t release(const char *owner)
{
    if (first_owned_pin(owner) < 0) {
        return ESP_ERR_NOT_FOUND;
    }
    esp_err_t error = signals_release(owner);
    if (error == ESP_ERR_NOT_FOUND) {
        error = buses_release(owner);
    }
    return error == ESP_ERR_NOT_FOUND ? audio_release(owner) : error;
}

static void release_all(cJSON *out)
{
    esp_err_t result = ESP_OK;
    char previous[SOC_GPIO_PIN_COUNT][OWNER_CAPACITY];
    memcpy(previous, owners, sizeof(previous));
    for (int pin = 0; pin < SOC_GPIO_PIN_COUNT; ++pin) {
        if (!owners[pin][0]) {
            continue;
        }
        bool first = true;
        for (int earlier = 0; earlier < pin; ++earlier) {
            if (strcmp(previous[pin], previous[earlier]) == 0) {
                first = false;
                break;
            }
        }
        if (first) {
            esp_err_t error = release(previous[pin]);
            if (result == ESP_OK) {
                result = error;
            }
        }
    }
    check(out, result);
}

static void device_identity(cJSON *out)
{
    esp_chip_info_t chip;
    esp_chip_info(&chip);
    char build[17];
    esp_app_get_elf_sha256(build, sizeof(build));
    cJSON_AddNumberToObject(out, "protocol", 1);
    cJSON_AddStringToObject(out, "chip", "ESP32-P4");
    cJSON_AddStringToObject(out, "version", esp_app_get_description()->version);
    cJSON_AddStringToObject(out, "build", build);
    cJSON_AddStringToObject(out, "boot_id", boot_id);
    cJSON_AddNumberToObject(out, "revision", chip.revision);
    cJSON_AddNumberToObject(out, "uptime_ms", (double)(esp_timer_get_time() / 1000));
}

static void device_info(cJSON *out)
{
    device_identity(out);
#if CONFIG_P4_TOOL_PROTECT_EPD
    cJSON_AddStringToObject(out, "board_profile", "epd");
#else
    cJSON_AddStringToObject(out, "board_profile", "bare");
#endif
    cJSON_AddNumberToObject(out, "reset_reason", esp_reset_reason());
    cJSON_AddNumberToObject(out, "free_heap", esp_get_free_heap_size());
    cJSON_AddNumberToObject(out, "minimum_free_heap", esp_get_minimum_free_heap_size());
    cJSON *serial = cJSON_AddObjectToObject(out, "serial");
    cJSON_AddNumberToObject(serial, "received", received_frames);
    cJSON_AddNumberToObject(serial, "accepted", accepted_frames);
    cJSON_AddNumberToObject(serial, "rejected", rejected_frames);
    cJSON_AddNumberToObject(serial, "framing_errors", framing_errors);
    cJSON_AddNumberToObject(serial, "max_request_bytes", LINE_CAPACITY - 1);
    cJSON_AddNumberToObject(serial, "partial_frame_timeout_ms", RX_IDLE_TIMEOUT_MS);
    cJSON_AddNumberToObject(serial, "received_bytes", (double)received_bytes);
    cJSON_AddNumberToObject(serial, "transmitted_bytes", (double)transmitted_bytes);
}

static void preflight(const cJSON *req, cJSON *out)
{
    const cJSON *list = cJSON_GetObjectItemCaseSensitive(req, "pins");
    int pins[SOC_GPIO_PIN_COUNT];
    if (!cJSON_IsArray(list) || cJSON_GetArraySize(list) == 0 ||
        cJSON_GetArraySize(list) > SOC_GPIO_PIN_COUNT) {
        fail(out, "invalid_argument", "pins must be a nonempty array of GPIO numbers.");
        return;
    }
    int count = 0;
    const cJSON *item;
    cJSON_ArrayForEach(item, list) {
        if (!cJSON_IsNumber(item) || item->valuedouble != (double)item->valueint ||
            item->valueint < -1 || item->valueint >= SOC_GPIO_PIN_COUNT) {
            fail(out, "invalid_pin", "Invalid GPIO number in pins.");
            return;
        }
        pins[count++] = item->valueint;
    }
    check_pin_set(out, string(req, "owner", ""), pins, count, flag(req, "allow_owned", false));
}

static void copy_config_fields(cJSON *dest, const cJSON *source)
{
    static const char *const fields[] = {
        "cmd", "pin", "mode", "pull", "level", "output_level", "drive", "engine", "channel", "timer",
        "hz", "bits", "duty", "duty_ticks", "actual_duty", "period_ticks", "actual_hz",
        "port", "role", "sda", "scl", "pullup", "address", "address_bits",
        "scl_wait_us", "broadcast", "host", "device", "mosi", "miso", "sclk", "cs",
        "io2", "io3", "io4", "io5", "io6", "io7", "data_lines", "max_bytes", "queue_depth", "lsb",
        "half_duplex", "three_wire", "cs_high", "cs_setup", "cs_hold", "input_delay_ns",
        "clock_source", "no_dummy",
        "loopback", "tx", "rx", "rts", "cts", "baud", "actual_baud", "data_bits",
        "parity", "stop_bits", "flow", "rx_buffer", "invert_cts", "invert_rts",
        "invert_rx", "invert_tx", "rx_xon", "rx_xoff", "edge", "filter_ns",
    };
    const cJSON *item;
    cJSON_ArrayForEach(item, source) {
        if (!item->string || cJSON_IsObject(item) || cJSON_IsArray(item) ||
            (cJSON_IsString(item) && strlen(item->valuestring) > 48)) {
            continue;
        }
        for (size_t i = 0; i < sizeof(fields) / sizeof(fields[0]); ++i) {
            if (strcmp(item->string, fields[i]) == 0) {
                cJSON *copy = cJSON_Duplicate(item, false);
                if (copy) {
                    cJSON_DeleteItemFromObjectCaseSensitive(dest, fields[i]);
                    cJSON_AddItemToObject(dest, fields[i], copy);
                }
                break;
            }
        }
    }
}

static void save_resource_config(const char *cmd, const cJSON *req, const cJSON *out)
{
    const char *kind = NULL;
    const char *selector = NULL;
    if (!cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(out, "ok"))) {
        return;
    }
    if (strcmp(cmd, "gpio.write_many") == 0) {
        const cJSON *level;
        cJSON_ArrayForEach(level, cJSON_GetObjectItemCaseSensitive(out, "levels")) {
            char pin_owner[OWNER_CAPACITY];
            snprintf(pin_owner, sizeof(pin_owner), "gpio:%d", field(level, "pin", -1));
            int pin = first_owned_pin(pin_owner);
            if (pin >= 0 && resource_configs[pin]) {
                copy_config_fields(resource_configs[pin], level);
                const cJSON *requested = cJSON_GetObjectItemCaseSensitive(level, "output_level");
                if (cJSON_IsNumber(requested)) {
                    cJSON_SetNumberValue(cJSON_GetObjectItemCaseSensitive(resource_configs[pin], "level"),
                                         requested->valueint);
                }
            }
        }
        return;
    }
    if (strcmp(cmd, "gpio.config") == 0 || strcmp(cmd, "gpio.write") == 0 ||
        strcmp(cmd, "gpio.counter_config") == 0) {
        kind = "gpio";
        selector = "pin";
    } else if (strcmp(cmd, "pwm.config") == 0 || strcmp(cmd, "pwm.write") == 0) {
        kind = string(req, "engine", "");
        selector = "channel";
    } else if (strcmp(cmd, "i2c.config") == 0) {
        kind = "i2c";
        selector = "port";
    } else if (strcmp(cmd, "spi.config") == 0 || strcmp(cmd, "spi.device_config") == 0) {
        kind = "spi";
        selector = "host";
    } else if (strcmp(cmd, "uart.config") == 0) {
        kind = "uart";
        selector = "port";
    } else {
        return;
    }
    char owner[OWNER_CAPACITY];
    if (strcmp(cmd, "spi.device_config") == 0) {
        snprintf(owner, sizeof(owner), "spi:%d:%d", field(req, "host", -1), field(req, "device", -1));
    } else {
        snprintf(owner, sizeof(owner), "%s:%d", kind, field(req, selector, -1));
    }
    int pin = first_owned_pin(owner);
    if (pin < 0) {
        return;
    }
    if (strcmp(cmd, "gpio.write") == 0 || strcmp(cmd, "pwm.write") == 0) {
        cJSON *current = resource_configs[pin];
        if (current) {
            const char *keys[] = {"level", "output_level", "duty", "duty_ticks", "actual_duty"};
            for (size_t i = 0; i < sizeof(keys) / sizeof(keys[0]); ++i) {
                const cJSON *item = strcmp(keys[i], "level") == 0
                    ? cJSON_GetObjectItemCaseSensitive(req, keys[i])
                    : cJSON_GetObjectItemCaseSensitive(out, keys[i]);
                if (!item) {
                    item = cJSON_GetObjectItemCaseSensitive(req, keys[i]);
                }
                if (item) {
                    cJSON_DeleteItemFromObjectCaseSensitive(current, keys[i]);
                    cJSON_AddItemToObject(current, keys[i], cJSON_Duplicate(item, true));
                }
            }
            if (cJSON_HasObjectItem(current, "duty_ticks")) {
                cJSON_DeleteItemFromObjectCaseSensitive(current, "duty");
            }
        }
        return;
    }
    cJSON *config = cJSON_CreateObject();
    if (!config) {
        return;
    }
    copy_config_fields(config, out);
    copy_config_fields(config, req);
    const cJSON *hz = cJSON_GetObjectItemCaseSensitive(out, "hz");
    if (cJSON_IsNumber(hz) && !cJSON_HasObjectItem(config, "actual_hz")) {
        cJSON_AddNumberToObject(config, "actual_hz", hz->valuedouble);
    }
    const cJSON *baud = cJSON_GetObjectItemCaseSensitive(out, "baud");
    if (cJSON_IsNumber(baud) && !cJSON_HasObjectItem(config, "actual_baud")) {
        cJSON_AddNumberToObject(config, "actual_baud", baud->valuedouble);
    }
    if (strcmp(cmd, "gpio.counter_config") == 0) {
        cJSON *current = resource_configs[pin];
        if (current) {
            cJSON_DeleteItemFromObjectCaseSensitive(current, "counter");
            if (strcmp(string(req, "edge", "both"), "none") != 0) {
                cJSON_AddItemToObject(current, "counter", config);
                return;
            }
        }
        cJSON_Delete(config);
        return;
    }
    if (strcmp(cmd, "gpio.config") == 0) {
        const cJSON *counter = cJSON_GetObjectItemCaseSensitive(resource_configs[pin], "counter");
        if (counter) {
            cJSON_AddItemToObject(config, "counter", cJSON_Duplicate(counter, true));
        }
    }
    if (cJSON_HasObjectItem(config, "duty_ticks")) {
        cJSON_DeleteItemFromObjectCaseSensitive(config, "duty");
    }
    cJSON_Delete(resource_configs[pin]);
    resource_configs[pin] = config;
}

static void dispatch(const char *cmd, const cJSON *req, cJSON *out)
{
    if (strcmp(cmd, "ping") == 0) {
        device_identity(out);
    } else if (strcmp(cmd, "info") == 0) {
        device_info(out);
    } else if (strcmp(cmd, "caps") == 0) {
        capabilities(out);
    } else if (strcmp(cmd, "state") == 0) {
        state(out);
    } else if (strcmp(cmd, "preflight") == 0) {
        preflight(req, out);
    } else if (strcmp(cmd, "release") == 0) {
        check(out, release(string(req, "owner", "")));
    } else if (strcmp(cmd, "reset") == 0) {
        release_all(out);
    } else if (strncmp(cmd, "i2s.", 4) == 0) {
        if (!audio_command(cmd, req, out)) {
            fail(out, "unknown_command", "The requested I2S command is not supported.");
        }
    } else if (!signals_command(cmd, req, out) && !buses_command(cmd, req, out)) {
        fail(out, "unknown_command", "The requested command is not supported.");
    } else {
        save_resource_config(cmd, req, out);
    }
}

static void send_reply(cJSON *out)
{
    if (!cJSON_PrintPreallocated(out, tx_line, sizeof(tx_line), false)) {
        int id = field(out, "id", 0);
        snprintf(tx_line, sizeof(tx_line),
                 "{\"id\":%d,\"ok\":false,\"code\":\"reply_too_large\",\"error\":\"Reply exceeds the serial limit.\"}",
                 id);
    }
    size_t length = strlen(tx_line);
    tx_line[length++] = '\n';
    const int written = uart_write_bytes(CONTROL_UART, tx_line, length);
    if (written > 0) {
        transmitted_bytes += written;
    }
}

static bool validate_json(const cJSON *node)
{
    const cJSON *item;
    if (cJSON_IsNumber(node)) {
        return isfinite(node->valuedouble);
    }
    cJSON_ArrayForEach(item, node) {
        if (cJSON_IsObject(node) && cJSON_GetObjectItemCaseSensitive(node, item->string) != item) {
            return false;
        }
        if (!validate_json(item)) {
            return false;
        }
    }
    return true;
}

static bool validate_flags(const cJSON *node, const char **invalid)
{
    static const char *const names[] = {
        "ack_check", "allow_owned", "broadcast", "clear", "cs_high", "half_duplex",
        "invert_bclk", "invert_cts", "invert_mclk", "invert_rts", "invert_rx", "invert_tx",
        "invert_ws", "loopback", "lsb",
        "multiline_address", "multiline_command", "nack", "no_dummy", "pullup",
        "replace", "three_wire",
    };
    const cJSON *item;
    cJSON_ArrayForEach(item, node) {
        if (item->string && !cJSON_IsBool(item)) {
            for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); ++i) {
                if (strcmp(item->string, names[i]) == 0) {
                    *invalid = item->string;
                    return false;
                }
            }
        }
        if ((cJSON_IsArray(item) || cJSON_IsObject(item)) && !validate_flags(item, invalid)) {
            return false;
        }
    }
    return true;
}

static void handle_line(const char *line, bool overflow)
{
    ++received_frames;
    // cJSON stores C strings, so reject escaped NULs as well as embedded NUL bytes.
    cJSON *req = (overflow || strstr(line, "\\u0000"))
        ? NULL : cJSON_ParseWithOpts(line, NULL, true);
    cJSON *out = cJSON_CreateObject();
    if (!out) {
        cJSON_Delete(req);
        return;
    }
    int id = field(req, "id", 0);
    cJSON_AddNumberToObject(out, "id", id > 0 ? id : 0);
    cJSON_AddBoolToObject(out, "ok", true);
    const char *cmd = string(req, "cmd", "");
    const char *invalid = NULL;
    if (overflow) {
        ++framing_errors;
        fail(out, "invalid_frame", "The serial line exceeded the limit or contained a NUL byte.");
    } else if (!cJSON_IsObject(req) || !validate_json(req)) {
        ++framing_errors;
        fail(out, "invalid_json", "Send one JSON object with unique keys and finite numbers per line.");
    } else if (id <= 0 || !cmd[0]) {
        fail(out, "invalid_request", "A positive integer id and a command string are required.");
    } else if (!validate_flags(req, &invalid)) {
        char message[80];
        snprintf(message, sizeof(message), "%s must be a boolean.", invalid);
        fail(out, "invalid_argument", message);
    } else {
        dispatch(cmd, req, out);
    }
    if (cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(out, "ok"))) {
        ++accepted_frames;
    } else {
        ++rejected_frames;
    }
    send_reply(out);
    cJSON_Delete(out);
    cJSON_Delete(req);
}

void app_main(void)
{
    snprintf(boot_id, sizeof(boot_id), "%08lx%08lx", (unsigned long)esp_random(),
             (unsigned long)esp_random());
    const uart_config_t configuration = {
        .baud_rate = CONTROL_BAUD,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    protect_system_pins();
    ESP_ERROR_CHECK(uart_driver_install(CONTROL_UART, LINE_CAPACITY * 2, 0, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_param_config(CONTROL_UART, &configuration));
    ESP_ERROR_CHECK(uart_set_pin(CONTROL_UART, U0TXD_GPIO_NUM, U0RXD_GPIO_NUM,
                                UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
    esp_log_level_set("*", ESP_LOG_NONE);
    size_t offset = 0;
    bool overflow = false;
    uint8_t buffer[256];
    while (true) {
        const TickType_t wait = (offset || overflow) ? pdMS_TO_TICKS(RX_IDLE_TIMEOUT_MS) : portMAX_DELAY;
        int length = uart_read_bytes(CONTROL_UART, buffer, 1, wait);
        if (length == 0) {
            if (offset || overflow) {
                ++received_frames;
                ++rejected_frames;
                ++framing_errors;
                offset = 0;
                overflow = false;
            }
            continue;
        }
        if (length != 1) {
            continue;
        }
        int available = uart_read_bytes(CONTROL_UART, buffer + 1, sizeof(buffer) - 1, 0);
        if (available > 0) {
            length += available;
        }
        received_bytes += length;
        for (int i = 0; i < length; ++i) {
            uint8_t character = buffer[i];
            if (character == '\n') {
                if (offset || overflow) {
                    rx_line[offset] = '\0';
                    handle_line(rx_line, overflow);
                }
                offset = 0;
                overflow = false;
            } else if (!character || offset >= sizeof(rx_line) - 1) {
                overflow = true;
            } else if (!overflow) {
                rx_line[offset++] = character;
            }
        }
    }
}
