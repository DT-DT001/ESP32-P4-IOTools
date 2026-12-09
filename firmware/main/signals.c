#include "control.h"

#include <limits.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/ledc.h"
#include "driver/mcpwm_prelude.h"
#include "driver/pulse_cnt.h"
#include "driver/uart.h"
#include "esp_adc/adc_cali_scheme.h"
#include "esp_adc/adc_continuous.h"
#include "esp_adc/adc_oneshot.h"
#include "esp_attr.h"
#include "esp_private/esp_gpio_reserve.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "soc/adc_struct.h"
#include "soc/lp_adc_struct.h"
#include "soc/lpperi_struct.h"
#include "soc/soc_caps.h"

enum { DUTY_SCALE = 10000, CONTROL_TIMEOUT_MS = 1000, UART_DATA_LIMIT = 512,
       UART_MAX_RX_BUFFER = 16384, GPIO_PCNT_MAX_GLITCH_NS = 12750 };
// HP UART uses PLL80 and a predivider of up to 256. LP UART uses XTAL/2
// without a predivider. Both baud dividers have 12 integer and 4 fractional bits.
enum { UART_HP_BAUD_MIN = 77, UART_LP_BAUD_MIN = 4883 };
enum { LEDC_SOURCE_HZ = 80000000, LEDC_FRACTION = 256, LEDC_DIV_MAX = 0x3ffff,
       LEDC_MAX_HZ = LEDC_SOURCE_HZ / 2, MCPWM_MAX_HZ = 5000000 };
enum { ADC_MAX_CAPTURE_SAMPLES = 512, ADC_FRAME_SAMPLES = 64, ADC_POOL_BYTES = 4096 };
enum { MCPWM_GROUPS = 2, MCPWM_TIMERS_PER_GROUP = 3, MCPWM_CHANNELS_PER_TIMER = 2,
       MCPWM_BANKS = MCPWM_GROUPS * MCPWM_TIMERS_PER_GROUP,
       MCPWM_CHANNELS = MCPWM_BANKS * MCPWM_CHANNELS_PER_TIMER };

typedef enum { GPIO_UNUSED, GPIO_INPUT, GPIO_OUTPUT } gpio_use_t;

typedef struct {
    pcnt_unit_handle_t unit;
    pcnt_channel_handle_t channel;
    bool enabled;
} gpio_counter_t;

typedef struct {
    unsigned reported;
    uint32_t ticks;
} pwm_duty_t;

typedef struct {
    unsigned users;
    uint32_t hz;
    unsigned bits;
} ledc_bank_t;

typedef struct {
    bool active;
    int pin;
    int bank;
    pwm_duty_t duty;
} ledc_output_t;

typedef struct {
    unsigned users;
    uint32_t requested_hz;
    uint32_t resolution;
    uint32_t period;
    bool enabled;
    mcpwm_timer_handle_t timer;
    mcpwm_oper_handle_t oper;
} mcpwm_bank_t;

typedef struct {
    mcpwm_bank_t *bank;
    mcpwm_cmpr_handle_t compare;
    mcpwm_gen_handle_t gen;
    int pin;
    pwm_duty_t duty;
} mcpwm_output_t;

typedef struct {
    bool active;
    uint64_t pin_mask;
    unsigned rx_buffer;
    unsigned inversion;
    bool software_flow;
} uart_state_t;

static gpio_use_t gpio_use[SOC_GPIO_PIN_COUNT];
static gpio_counter_t gpio_counters[SOC_GPIO_PIN_COUNT];
static adc_oneshot_unit_handle_t adc_units[SOC_ADC_PERIPH_NUM];
#if ADC_CALI_SCHEME_CURVE_FITTING_SUPPORTED
typedef struct {
    adc_cali_handle_t handle;
    adc_atten_t attenuation;
} adc_calibration_t;

static adc_calibration_t adc_calibration[SOC_ADC_PERIPH_NUM][SOC_ADC_MAX_CHANNEL_NUM];
#endif
static ledc_bank_t ledc_banks[SOC_LEDC_TIMER_NUM];
static ledc_output_t ledc_outputs[SOC_LEDC_CHANNEL_NUM];
static mcpwm_bank_t mcpwm_banks[MCPWM_BANKS];
static mcpwm_output_t mcpwm_outputs[MCPWM_CHANNELS];
static uart_state_t uart_ports[UART_NUM_MAX];

static bool range(int value, int minimum, int maximum)
{
    return value >= minimum && value <= maximum;
}

static bool equal(const char *a, const char *b)
{
    return strcmp(a, b) == 0;
}

static void pin_owner(char owner[16], const char *kind, int channel)
{
    snprintf(owner, 16, "%s:%d", kind, channel);
}

static bool parse_owner(const char *owner, const char *prefix, int size, int *channel)
{
    size_t prefix_size = strlen(prefix);
    if (strncmp(owner, prefix, prefix_size) || owner[prefix_size] != ':') {
        return false;
    }
    const char *digits = owner + prefix_size + 1;
    char *end;
    long index = strtol(digits, &end, 10);
    char canonical[16];
    if (end == digits || *end || index < 0 || index >= size) {
        return false;
    }
    pin_owner(canonical, prefix, (int)index);
    if (!equal(canonical, owner)) {
        return false;
    }
    *channel = (int)index;
    return true;
}

static esp_err_t gpio_counter_stop(gpio_counter_t *counter)
{
    esp_err_t error = ESP_OK;
    if (counter->enabled) {
        error = pcnt_unit_stop(counter->unit);
        if (error == ESP_OK) error = pcnt_unit_disable(counter->unit);
        if (error != ESP_OK) return error;
        counter->enabled = false;
    }
    if (counter->channel) {
        error = pcnt_del_channel(counter->channel);
        if (error != ESP_OK) return error;
        counter->channel = NULL;
    }
    if (counter->unit) {
        error = pcnt_del_unit(counter->unit);
        if (error == ESP_OK) counter->unit = NULL;
    }
    return error;
}

static esp_err_t gpio_counter_start(gpio_counter_t *counter, int pin, bool rise, bool fall, unsigned filter)
{
    const int edge_limit = INT16_MAX;
    const pcnt_unit_config_t unit_config = {.low_limit = INT16_MIN, .high_limit = edge_limit, .flags.accum_count = true};
    const pcnt_chan_config_t channel_config = {.edge_gpio_num = pin, .level_gpio_num = -1};
    const pcnt_glitch_filter_config_t glitch_config = {.max_glitch_ns = filter};
    esp_err_t error = pcnt_new_unit(&unit_config, &counter->unit);
    if (error == ESP_OK && filter) error = pcnt_unit_set_glitch_filter(counter->unit, &glitch_config);
    if (error == ESP_OK) error = pcnt_new_channel(counter->unit, &channel_config, &counter->channel);
    if (error == ESP_OK) error = pcnt_channel_set_edge_action(counter->channel,
        rise ? PCNT_CHANNEL_EDGE_ACTION_INCREASE : PCNT_CHANNEL_EDGE_ACTION_HOLD,
        fall ? PCNT_CHANNEL_EDGE_ACTION_INCREASE : PCNT_CHANNEL_EDGE_ACTION_HOLD);
    if (error == ESP_OK) error = pcnt_unit_add_watch_point(counter->unit, edge_limit);
    if (error == ESP_OK) {
        error = pcnt_unit_enable(counter->unit);
        counter->enabled = error == ESP_OK;
    }
    if (error == ESP_OK) error = pcnt_unit_clear_count(counter->unit);
    if (error == ESP_OK) error = pcnt_unit_start(counter->unit);
    if (error != ESP_OK) gpio_counter_stop(counter);
    return error;
}

static void gpio_counter_config(int pin, const cJSON *req, cJSON *out)
{
    const char *edge = string(req, "edge", "both");
    int filter = field(req, "filter_ns", 0);
    bool rise = equal(edge, "rising") || equal(edge, "both");
    bool fall = equal(edge, "falling") || equal(edge, "both");
    if ((!rise && !fall && !equal(edge, "none")) || !range(filter, 0, GPIO_PCNT_MAX_GLITCH_NS)) {
        fail(out, "invalid_argument", "Select rising, falling, both, or none, with a 0–12750 ns glitch filter");
        return;
    }
    gpio_counter_t *counter = &gpio_counters[pin];
    if (!rise && !fall) {
        check(out, gpio_counter_stop(counter));
        return;
    }
    if (counter->unit) {
        fail(out, "invalid_state", "Disable the counter before changing its configuration");
        return;
    }
    check(out, gpio_counter_start(counter, pin, rise, fall, filter));
}

static void gpio_counter_read(int pin, const cJSON *req, cJSON *out)
{
    const gpio_counter_t *counter = &gpio_counters[pin];
    if (!counter->enabled) {
        fail(out, "invalid_state", "Configure this GPIO's edge counter first");
        return;
    }
    int count = 0;
    esp_err_t error = pcnt_unit_get_count(counter->unit, &count);
    if (error == ESP_OK && flag(req, "clear", false)) error = pcnt_unit_clear_count(counter->unit);
    if (check(out, error)) cJSON_AddNumberToObject(out, "count", count);
}

static void gpio_batch(bool write, const cJSON *req, cJSON *out)
{
    const cJSON *entries = cJSON_GetObjectItemCaseSensitive(req, write ? "levels" : "pins");
    int count = cJSON_GetArraySize(entries);
    if (!cJSON_IsArray(entries) || !range(count, 1, SOC_GPIO_PIN_COUNT)) {
        fail(out, "invalid_argument", "Supply at least one GPIO and no more than 55 entries");
        return;
    }
    int pins[SOC_GPIO_PIN_COUNT];
    int levels[SOC_GPIO_PIN_COUNT];
    uint64_t seen = 0;
    const cJSON *item = NULL;
    int index = 0;
    cJSON_ArrayForEach(item, entries) {
        int pin = write ? field(item, "pin", -1) : item->valueint;
        int level = write ? field(item, "level", -1) : 0;
        if ((!write && (!cJSON_IsNumber(item) || item->valuedouble != (double)pin)) ||
                !GPIO_IS_VALID_GPIO(pin) || !range(level, 0, 1) || (seen & (UINT64_C(1) << pin))) {
            fail(out, "invalid_argument", "Batch includes an invalid or duplicate GPIO or level");
            return;
        }
        if (gpio_use[pin] == GPIO_UNUSED || (write && gpio_use[pin] != GPIO_OUTPUT)) {
            fail(out, "invalid_state", "Each GPIO must be configured before it can be read or written");
            cJSON_AddNumberToObject(out, "pin", pin);
            return;
        }
        seen |= UINT64_C(1) << pin;
        pins[index] = pin;
        levels[index++] = level;
    }
    if (write) {
        for (int i = 0; i < count; i++) {
            if (!check(out, gpio_set_level(pins[i], levels[i]))) return;
        }
    }
    cJSON *result = cJSON_AddArrayToObject(out, "levels");
    for (int i = 0; i < count; i++) {
        cJSON *level = cJSON_CreateObject();
        cJSON_AddItemToArray(result, level);
        cJSON_AddNumberToObject(level, "pin", pins[i]);
        cJSON_AddNumberToObject(level, "level", gpio_get_level(pins[i]));
        if (write) cJSON_AddNumberToObject(level, "output_level", levels[i]);
    }
}

static void gpio_command(const char *cmd, const cJSON *req, cJSON *out)
{
    int pin = field(req, "pin", -1);
    if (!GPIO_IS_VALID_GPIO(pin)) {
        fail(out, "invalid_argument", "Invalid GPIO number");
        return;
    }

    if (equal(cmd, "gpio.counter") || equal(cmd, "gpio.counter_config")) {
        if (gpio_use[pin] == GPIO_UNUSED) {
            fail(out, "invalid_state", "Configure this GPIO before using its edge counter");
        } else if (equal(cmd, "gpio.counter")) {
            gpio_counter_read(pin, req, out);
        } else {
            gpio_counter_config(pin, req, out);
        }
        return;
    }

    if (equal(cmd, "gpio.read")) {
        if (gpio_use[pin] == GPIO_UNUSED) {
            fail(out, "invalid_state", "Configure this GPIO before reading it");
        } else {
            cJSON_AddNumberToObject(out, "level", gpio_get_level(pin));
        }
        return;
    }

    int level = field(req, "level", equal(cmd, "gpio.config") ? 0 : -1);
    if (!range(level, 0, 1)) {
        fail(out, "invalid_argument", "GPIO level must be 0 or 1");
        return;
    }
    if (equal(cmd, "gpio.write")) {
        if (gpio_use[pin] != GPIO_OUTPUT) {
            fail(out, "invalid_state", "Configure this GPIO as an output before writing it");
        } else if (check(out, gpio_set_level(pin, level))) {
            cJSON_AddNumberToObject(out, "level", gpio_get_level(pin));
            cJSON_AddNumberToObject(out, "output_level", level);
        }
        return;
    }

    const char *mode = string(req, "mode", "in");
    const char *pull = string(req, "pull", "none");
    int drive = field(req, "drive", GPIO_DRIVE_CAP_DEFAULT);
    bool open_drain = equal(mode, "od");
    bool output = equal(mode, "out") || open_drain;
    bool up = equal(pull, "up");
    bool down = equal(pull, "down");
    if ((!output && !equal(mode, "in")) || (!up && !down && !equal(pull, "none")) || !range(drive, 0, 3)) {
        fail(out, "invalid_argument", "Invalid GPIO mode, pull, or drive strength");
        return;
    }

    char owner[16];
    pin_owner(owner, "gpio", pin);
    bool new_pin = gpio_use[pin] == GPIO_UNUSED;
    if (new_pin && !claim(out, owner, &pin, 1)) {
        return;
    }
    gpio_config_t config = {
        .pin_bit_mask = UINT64_C(1) << pin,
        .mode = open_drain ? GPIO_MODE_INPUT_OUTPUT_OD : output ? GPIO_MODE_INPUT_OUTPUT : GPIO_MODE_INPUT,
        .pull_up_en = up,
        .pull_down_en = down,
        .intr_type = GPIO_INTR_DISABLE,
    };
    if (gpio_use[pin] == GPIO_OUTPUT) {
        esp_gpio_revoke(config.pin_bit_mask);
    }
    esp_err_t error = output ? gpio_set_level(pin, level) : ESP_OK;
    if (error == ESP_OK && output) error = gpio_set_drive_capability(pin, drive);
    if (error == ESP_OK) {
        error = gpio_config(&config);
    }
    if (check(out, error)) {
        gpio_use[pin] = output ? GPIO_OUTPUT : GPIO_INPUT;
        cJSON_AddNumberToObject(out, "level", gpio_get_level(pin));
        if (output) {
            cJSON_AddNumberToObject(out, "drive", drive);
            cJSON_AddNumberToObject(out, "output_level", level);
        }
    } else if (new_pin) {
        unclaim(owner);
    }
}

static bool adc_read_config(const cJSON *req, cJSON *out, int *pin, adc_unit_t *unit,
                            adc_channel_t *channel, adc_atten_t *attenuation)
{
    *pin = field(req, "pin", -1);
    switch (field(req, "atten", 12)) {
    case 0: *attenuation = ADC_ATTEN_DB_0; break;
    case 2: *attenuation = ADC_ATTEN_DB_2_5; break;
    case 6: *attenuation = ADC_ATTEN_DB_6; break;
    case 12: *attenuation = ADC_ATTEN_DB_12; break;
    default:
        fail(out, "invalid_argument", "ADC attenuation must be 0, 2, 6 or 12 dB");
        return false;
    }
    if (adc_oneshot_io_to_channel(*pin, unit, channel) != ESP_OK || *channel >= SOC_ADC_CHANNEL_NUM(*unit)) {
        fail(out, "invalid_argument", "Use an ADC-capable GPIO");
        return false;
    }
    return true;
}

#if ADC_CALI_SCHEME_CURVE_FITTING_SUPPORTED
static void adc_add_calibrated_value(cJSON *out, adc_unit_t unit, adc_channel_t channel, adc_atten_t atten, int raw)
{
    adc_calibration_t *cache = &adc_calibration[unit][channel];
    if (cache->handle && cache->attenuation != atten) {
        esp_err_t error = adc_cali_delete_scheme_curve_fitting(cache->handle);
        if (error != ESP_OK) return;
        cache->handle = NULL;
    }
    if (!cache->handle) {
        const adc_cali_curve_fitting_config_t curve = {
            .unit_id = unit, .chan = channel, .atten = atten, .bitwidth = ADC_BITWIDTH_12,
        };
        if (adc_cali_create_scheme_curve_fitting(&curve, &cache->handle) != ESP_OK) return;
        cache->attenuation = atten;
    }
    int millivolts;
    if (adc_cali_raw_to_voltage(cache->handle, raw, &millivolts) == ESP_OK) {
        cJSON_AddNumberToObject(out, "mv", millivolts);
    }
}
#endif

static void adc_read_command(const cJSON *req, cJSON *out)
{
    int samples = field(req, "samples", 1);
    if (!range(samples, 1, 64)) {
        fail(out, "invalid_argument", "Supply 1–64 ADC samples");
        return;
    }
    int pin;
    adc_unit_t unit;
    adc_channel_t channel;
    adc_atten_t atten;
    if (!adc_read_config(req, out, &pin, &unit, &channel, &atten)) return;
    char owner[16];
    pin_owner(owner, "adc", pin);
    if (!claim(out, owner, &pin, 1)) {
        return;
    }

    esp_err_t error = ESP_OK;
    if (!adc_units[unit]) {
        const adc_oneshot_unit_init_cfg_t init = {.unit_id = unit};
        error = adc_oneshot_new_unit(&init, &adc_units[unit]);
    }
    const adc_oneshot_chan_cfg_t config = {.atten = atten, .bitwidth = ADC_BITWIDTH_12};
    if (error == ESP_OK) {
        error = adc_oneshot_config_channel(adc_units[unit], channel, &config);
    }
    int sum = 0;
    int min = INT_MAX;
    int max = 0;
    uint64_t squares = 0;
    for (int index = 0; error == ESP_OK && index < samples; index++) {
        int reading = 0;
        error = adc_oneshot_read(adc_units[unit], channel, &reading);
        sum += reading;
        squares += (uint64_t)reading * reading;
        if (reading < min) min = reading;
        if (reading > max) max = reading;
    }
    if (check(out, error)) {
        int raw = (sum + samples / 2) / samples;
        cJSON_AddNumberToObject(out, "raw", raw);
        cJSON_AddNumberToObject(out, "unit", unit + 1);
        cJSON_AddNumberToObject(out, "channel", channel);
        cJSON_AddNumberToObject(out, "samples", samples);
        cJSON_AddNumberToObject(out, "min", min);
        cJSON_AddNumberToObject(out, "max", max);
        double mean = (double)sum / samples;
        double variance = (double)squares / samples - mean * mean;
        cJSON_AddNumberToObject(out, "stddev", sqrt(fmax(0.0, variance)));
#if ADC_CALI_SCHEME_CURVE_FITTING_SUPPORTED
        adc_add_calibrated_value(out, unit, channel, atten, raw);
#endif
    }
    unclaim(owner);
}

typedef struct {
    unsigned words;
    unsigned nonzero_words;
    unsigned matching_words;
    uint32_t first_word;
    uint32_t sample_status;
    uint32_t pattern_word;
    uint32_t ctrl;
    uint32_t mux;
    uint32_t pad;
    int first_unit;
    int first_channel;
} adc_capture_stats_t;

static esp_err_t adc_collect(adc_continuous_handle_t handle, adc_unit_t unit, adc_channel_t channel,
                             uint16_t *samples, int count, int timeout, adc_capture_stats_t *stats)
{
    uint8_t frame[ADC_FRAME_SAMPLES * SOC_ADC_DIGI_RESULT_BYTES] __attribute__((aligned(4)));
    adc_continuous_data_t parsed[ADC_FRAME_SAMPLES];
    int64_t deadline = esp_timer_get_time() + timeout * 1000;
    int captured = 0;
    while (captured < count) {
        int64_t remaining = deadline - esp_timer_get_time();
        if (remaining <= 0) return stats->words ? ESP_ERR_INVALID_RESPONSE : ESP_ERR_TIMEOUT;
        uint32_t bytes = 0;
        esp_err_t error = adc_continuous_read(handle, frame, sizeof(frame), &bytes, (remaining + 999) / 1000);
        if (error != ESP_OK) return error == ESP_ERR_TIMEOUT && stats->words ? ESP_ERR_INVALID_RESPONSE : error;
        uint32_t length = 0;
        error = adc_continuous_parse_data(handle, frame, bytes, parsed, &length);
        if (error != ESP_OK) return error;
        if (!stats->words && length) {
            memcpy(&stats->first_word, frame, sizeof(stats->first_word));
            stats->first_unit = parsed[0].unit + 1;
            stats->first_channel = parsed[0].channel;
        }
        stats->words += length;
        for (unsigned i = 0; i < length && captured < count; i++) {
            uint32_t word;
            memcpy(&word, frame + i * SOC_ADC_DIGI_RESULT_BYTES, sizeof(word));
            stats->nonzero_words += word != 0;
            if (parsed[i].valid && parsed[i].unit == unit && parsed[i].channel == channel) {
                samples[captured++] = parsed[i].raw_data;
                stats->matching_words++;
            }
        }
    }
    return ESP_OK;
}

static esp_err_t adc_run_capture(adc_unit_t unit, adc_channel_t channel, adc_atten_t atten,
                                 int hz, uint16_t *samples, int count, int timeout, adc_capture_stats_t *stats)
{
    for (int i = 0; i < SOC_ADC_PERIPH_NUM; i++) {
        if (adc_units[i]) {
            esp_err_t error = adc_oneshot_del_unit(adc_units[i]);
            if (error != ESP_OK) return error;
            adc_units[i] = NULL;
        }
    }
    adc_continuous_handle_t handle = NULL;
    const adc_continuous_handle_cfg_t buffer = {
        .conv_frame_size = ADC_FRAME_SAMPLES * SOC_ADC_DIGI_RESULT_BYTES,
        .max_store_buf_size = ADC_POOL_BYTES,
    };
    esp_err_t error = adc_continuous_new_handle(&buffer, &handle);
    if (error != ESP_OK) return error;

    const adc_digi_pattern_config_t conversion = {
        .atten = atten, .channel = channel, .unit = unit, .bit_width = ADC_BITWIDTH_12,
    };
    // Keep both pattern entries on the requested channel, including when
    // the controller alternates pattern positions in continuous mode.
    adc_digi_pattern_config_t pattern[] = {conversion, conversion};
    const adc_continuous_config_t config = {
        .pattern_num = sizeof(pattern) / sizeof(*pattern), .adc_pattern = pattern, .sample_freq_hz = hz,
        .conv_mode = unit == ADC_UNIT_1 ? ADC_CONV_SINGLE_UNIT_1 : ADC_CONV_SINGLE_UNIT_2,
    };
    error = adc_continuous_config(handle, &config);
    if (error == ESP_OK) {
        // Deleting the oneshot unit gates LP ADC on ESP32-P4. IDF 6.1 selects
        // the digital controller before enabling that gate in continuous mode.
        // Enable the mux's clock first so those writes take effect.
        bool clock_was_enabled = LPPERI.clk_en.ck_en_lp_adc;
        LPPERI.clk_en.ck_en_lp_adc = 1;
        error = adc_continuous_start(handle);
        if (error != ESP_OK) LPPERI.clk_en.ck_en_lp_adc = clock_was_enabled;
    }
    if (error == ESP_OK) {
        error = adc_collect(handle, unit, channel, samples, count, timeout, stats);
        if (error != ESP_OK) {
            stats->sample_status = ADC.sar1_data_status.val;
            stats->pattern_word = unit == ADC_UNIT_1 ? ADC.sar1_patt_tab[0].val : ADC.sar2_patt_tab[0].val;
            stats->ctrl = ADC.ctrl_reg.val;
            stats->mux = unit == ADC_UNIT_1 ? LP_ADC.meas1_mux.val : LP_ADC.meas2_mux.val;
            stats->pad = unit == ADC_UNIT_1 ? LP_ADC.meas1_ctrl2.val : LP_ADC.meas2_ctrl2.val;
        }
        esp_err_t stop_error = adc_continuous_stop(handle);
        if (error == ESP_OK) error = stop_error;
    }
    esp_err_t teardown_error = adc_continuous_deinit(handle);
    return error != ESP_OK ? error : teardown_error;
}

static void adc_capture_command(const cJSON *req, cJSON *out)
{
    int count = field(req, "samples", 128);
    int timeout = field(req, "timeout", CONTROL_TIMEOUT_MS);
    int hz = field(req, "hz", 10000);
    if (!range(count, 1, ADC_MAX_CAPTURE_SAMPLES) || !range(timeout, 1, CONTROL_TIMEOUT_MS) ||
        !range(hz, SOC_ADC_SAMPLE_FREQ_THRES_LOW, SOC_ADC_SAMPLE_FREQ_THRES_HIGH)) {
        fail(out, "invalid_argument", "ADC capture requires 611–83333 Hz, 1–512 samples, and 1–1000 ms timeout");
        return;
    }
    int pin;
    adc_unit_t unit;
    adc_channel_t channel;
    adc_atten_t atten;
    if (!adc_read_config(req, out, &pin, &unit, &channel, &atten)) return;
    char owner[16];
    pin_owner(owner, "adc", pin);
    if (!claim(out, owner, &pin, 1)) return;
    uint16_t samples[ADC_MAX_CAPTURE_SAMPLES];
    adc_capture_stats_t stats = {0};
    esp_err_t error = adc_run_capture(unit, channel, atten, hz, samples, count, timeout, &stats);
    unclaim(owner);
    if (!check(out, error)) {
        cJSON_AddNumberToObject(out, "dma_words", stats.words);
        if (stats.words) {
            cJSON_AddNumberToObject(out, "dma_first_word", stats.first_word);
            cJSON_AddNumberToObject(out, "dma_first_unit", stats.first_unit);
            cJSON_AddNumberToObject(out, "dma_first_channel", stats.first_channel);
            cJSON_AddNumberToObject(out, "dma_nonzero_words", stats.nonzero_words);
            cJSON_AddNumberToObject(out, "dma_matching_words", stats.matching_words);
        }
        cJSON_AddNumberToObject(out, "adc_status", stats.sample_status);
        cJSON_AddNumberToObject(out, "adc_pattern", stats.pattern_word);
        cJSON_AddNumberToObject(out, "adc_control", stats.ctrl);
        cJSON_AddNumberToObject(out, "adc_mux", stats.mux);
        cJSON_AddNumberToObject(out, "adc_pad", stats.pad);
        return;
    }
    cJSON_AddNumberToObject(out, "count", count);
    cJSON_AddNumberToObject(out, "hz", hz);
    cJSON_AddNumberToObject(out, "unit", unit + 1);
    cJSON_AddNumberToObject(out, "channel", channel);
    cJSON *values = cJSON_AddArrayToObject(out, "raw");
    for (int i = 0; i < count; i++) {
        cJSON_AddItemToArray(values, cJSON_CreateNumber(samples[i]));
    }
}

static int choose_ledc_bank(unsigned hz, unsigned bits)
{
    int available = -1;
    for (int i = 0; i < SOC_LEDC_TIMER_NUM; i++) {
        ledc_bank_t *bank = &ledc_banks[i];
        if (bank->users && bank->hz == hz && bank->bits == bits) {
            return i;
        }
        if (!bank->users && available == -1) {
            available = i;
        }
    }
    return available;
}

static esp_err_t ledc_bank_stop(int bank)
{
    esp_err_t error = ledc_timer_pause(LEDC_LOW_SPEED_MODE, bank);
    if (error != ESP_OK) {
        return error;
    }
    const ledc_timer_config_t config = {
        .speed_mode = LEDC_LOW_SPEED_MODE, .timer_num = bank, .deconfigure = true,
    };
    return ledc_timer_config(&config);
}

static uint32_t duty_ticks(uint32_t period, unsigned duty)
{
    return ((uint64_t)period * duty + DUTY_SCALE / 2) / DUTY_SCALE;
}

static uint64_t ledc_divider(unsigned hz, uint32_t period)
{
    uint64_t denominator = (uint64_t)hz * period;
    return ((uint64_t)LEDC_SOURCE_HZ * LEDC_FRACTION + denominator / 2) / denominator;
}

static bool pwm_read_duty(const cJSON *req, cJSON *out, uint32_t period, pwm_duty_t *result)
{
    bool have_duty = cJSON_HasObjectItem(req, "duty");
    bool have_ticks = cJSON_HasObjectItem(req, "duty_ticks");
    int value = field(req, have_duty ? "duty" : "duty_ticks", -1);
    if (have_duty == have_ticks || !range(value, 0, have_duty ? DUTY_SCALE : (int)period)) {
        fail(out, "invalid_argument", "Supply either duty (0–10000) or duty_ticks (0–period_ticks)");
        cJSON_AddNumberToObject(out, "period_ticks", period);
        return false;
    }
    result->ticks = have_ticks ? value : duty_ticks(period, value);
    result->reported = have_duty ? value : ((uint64_t)value * DUTY_SCALE + period / 2) / period;
    return true;
}

static esp_err_t ledc_output_write(int channel, pwm_duty_t duty)
{
    ledc_output_t *output = &ledc_outputs[channel];
    uint32_t period = UINT32_C(1) << ledc_banks[output->bank].bits;
    uint32_t ticks = duty.ticks;
    esp_err_t error;
    if (ticks == 0 || ticks == period) {
        error = ledc_stop(LEDC_LOW_SPEED_MODE, channel, ticks == period);
    } else {
        error = ledc_set_duty(LEDC_LOW_SPEED_MODE, channel, ticks);
        if (error == ESP_OK) {
            error = ledc_update_duty(LEDC_LOW_SPEED_MODE, channel);
        }
    }
    if (error == ESP_OK) {
        output->duty = duty;
    }
    return error;
}

static esp_err_t ledc_output_stop(int channel)
{
    ledc_output_t *output = &ledc_outputs[channel];
    const ledc_channel_config_t config = {
        .speed_mode = LEDC_LOW_SPEED_MODE, .channel = channel, .deconfigure = true,
    };
    esp_err_t error = ledc_channel_config(&config);
    if (error != ESP_OK) {
        return error;
    }
    int bank = output->bank;
    output->active = false;
    if (--ledc_banks[bank].users == 0) {
        return ledc_bank_stop(bank);
    }
    return ESP_OK;
}

static esp_err_t ledc_output_start(int channel, int pin, unsigned hz, unsigned bits, pwm_duty_t duty, int bank)
{
    ledc_bank_t *clock = &ledc_banks[bank];
    bool start_timer = clock->users == 0;
    if (start_timer) {
        const ledc_timer_config_t timer = {
            .speed_mode = LEDC_LOW_SPEED_MODE, .timer_num = bank,
            .duty_resolution = bits, .freq_hz = hz, .clk_cfg = LEDC_USE_PLL_DIV_CLK,
        };
        esp_err_t error = ledc_timer_config(&timer);
        if (error != ESP_OK) {
            return error;
        }
        clock->hz = hz;
        clock->bits = bits;
    }
    const ledc_channel_config_t assign = {
        .gpio_num = pin, .speed_mode = LEDC_LOW_SPEED_MODE, .channel = channel, .timer_sel = bank,
    };
    esp_err_t error = ledc_channel_config(&assign);
    if (error != ESP_OK) {
        if (start_timer) {
            ledc_bank_stop(bank);
        }
        return error;
    }
    clock->users++;
    ledc_outputs[channel] = (ledc_output_t){.active = true, .pin = pin, .bank = bank};
    error = ledc_output_write(channel, duty);
    if (error != ESP_OK) {
        ledc_output_stop(channel);
    }
    return error;
}

static mcpwm_bank_t *choose_mcpwm_bank(unsigned hz)
{
    mcpwm_bank_t *available = NULL;
    for (int i = 0; i < MCPWM_BANKS; i++) {
        mcpwm_bank_t *bank = &mcpwm_banks[i];
        if (bank->users && bank->users < MCPWM_CHANNELS_PER_TIMER && bank->requested_hz == hz) {
            return bank;
        }
        if (!bank->users && !bank->timer && !available) {
            available = bank;
        }
    }
    return available;
}

static esp_err_t mcpwm_bank_stop(mcpwm_bank_t *bank)
{
    esp_err_t error;
    if (bank->oper) {
        error = mcpwm_del_operator(bank->oper);
        if (error != ESP_OK) {
            return error;
        }
        bank->oper = NULL;
    }
    if (bank->enabled) {
        error = mcpwm_timer_start_stop(bank->timer, MCPWM_TIMER_STOP_EMPTY);
        if (error == ESP_OK) {
            error = mcpwm_timer_disable(bank->timer);
        }
        if (error != ESP_OK) {
            return error;
        }
        bank->enabled = false;
    }
    if (bank->timer) {
        error = mcpwm_del_timer(bank->timer);
        if (error != ESP_OK) {
            return error;
        }
    }
    *bank = (mcpwm_bank_t){0};
    return ESP_OK;
}

static esp_err_t mcpwm_output_stop(mcpwm_output_t *output)
{
    esp_err_t error;
    if (output->gen) {
        error = mcpwm_del_generator(output->gen);
        if (error != ESP_OK) {
            return error;
        }
        output->gen = NULL;
    }
    if (output->compare) {
        error = mcpwm_del_comparator(output->compare);
        if (error != ESP_OK) {
            return error;
        }
        output->compare = NULL;
    }
    mcpwm_bank_t *bank = output->bank;
    output->bank = NULL;
    return --bank->users == 0 ? mcpwm_bank_stop(bank) : ESP_OK;
}

static esp_err_t mcpwm_output_write(mcpwm_output_t *output, pwm_duty_t duty)
{
    uint32_t ticks = duty.ticks;
    esp_err_t error;
    if (ticks == 0 || ticks == output->bank->period) {
        error = mcpwm_generator_set_force_level(output->gen, ticks != 0, true);
    } else {
        error = mcpwm_comparator_set_compare_value(output->compare, ticks);
        if (error == ESP_OK) {
            error = mcpwm_generator_set_force_level(output->gen, -1, true);
        }
    }
    if (error == ESP_OK) {
        output->duty = duty;
    }
    return error;
}

static uint32_t mcpwm_period_ticks(unsigned hz, uint32_t *resolution)
{
    // Each divider is exact at the ESP32-P4's 40 MHz XTAL clock. Keeping the
    // group divider at 1 lets timers with different resolutions coexist.
    static const unsigned dividers[] = {1, 2, 4, 8, 16, 32, 64, 128, 256};
    unsigned i = 0;
    uint32_t period;
    do {
        *resolution = 40000000 / dividers[i++];
        period = (*resolution + hz / 2) / hz;
    } while (period > UINT16_MAX && i < sizeof(dividers) / sizeof(*dividers));
    return period;
}

static esp_err_t mcpwm_bank_start(mcpwm_bank_t *bank, unsigned hz)
{
    bank->period = mcpwm_period_ticks(hz, &bank->resolution);
    const mcpwm_timer_config_t timer = {
        .group_id = (bank - mcpwm_banks) / MCPWM_TIMERS_PER_GROUP,
        .clk_src = MCPWM_TIMER_CLK_SRC_XTAL, .resolution_hz = bank->resolution,
        .count_mode = MCPWM_TIMER_COUNT_MODE_UP, .period_ticks = bank->period,
    };
    const mcpwm_operator_config_t oper = {.group_id = timer.group_id};
    esp_err_t error = mcpwm_new_timer(&timer, &bank->timer);
    if (error == ESP_OK) error = mcpwm_new_operator(&oper, &bank->oper);
    if (error == ESP_OK) error = mcpwm_operator_connect_timer(bank->oper, bank->timer);
    if (error == ESP_OK) error = mcpwm_timer_enable(bank->timer);
    if (error == ESP_OK) {
        bank->enabled = true;
        bank->requested_hz = hz;
    }
    return error;
}

static esp_err_t mcpwm_output_start(mcpwm_output_t *output, int pin, unsigned hz, pwm_duty_t duty, mcpwm_bank_t *bank)
{
    bool start_timer = bank->users == 0;
    *output = (mcpwm_output_t){.bank = bank, .pin = pin};
    bank->users++;
    esp_err_t error = start_timer ? mcpwm_bank_start(bank, hz) : ESP_OK;
    const mcpwm_comparator_config_t compare = {.flags.update_cmp_on_tez = true};
    const mcpwm_generator_config_t generator = {.gen_gpio_num = pin};
    if (error == ESP_OK) error = mcpwm_new_comparator(bank->oper, &compare, &output->compare);
    if (error == ESP_OK) error = mcpwm_new_generator(bank->oper, &generator, &output->gen);
    if (error == ESP_OK) error = mcpwm_generator_set_action_on_timer_event(output->gen,
            MCPWM_GEN_TIMER_EVENT_ACTION(MCPWM_TIMER_DIRECTION_UP, MCPWM_TIMER_EVENT_EMPTY, MCPWM_GEN_ACTION_HIGH));
    if (error == ESP_OK) error = mcpwm_generator_set_action_on_compare_event(output->gen,
            MCPWM_GEN_COMPARE_EVENT_ACTION(MCPWM_TIMER_DIRECTION_UP, output->compare, MCPWM_GEN_ACTION_LOW));
    if (error == ESP_OK) error = mcpwm_output_write(output, duty);
    if (error == ESP_OK && start_timer) error = mcpwm_timer_start_stop(bank->timer, MCPWM_TIMER_START_NO_STOP);
    if (error != ESP_OK) {
        mcpwm_output_stop(output);
    }
    return error;
}

static void pwm_result(cJSON *out, bool ledc, int channel)
{
    pwm_duty_t duty;
    uint32_t period;
    double hz;
    unsigned requested_hz;
    if (ledc) {
        const ledc_output_t *output = &ledc_outputs[channel];
        duty = output->duty;
        period = UINT32_C(1) << ledc_banks[output->bank].bits;
        requested_hz = ledc_banks[output->bank].hz;
        hz = (double)LEDC_SOURCE_HZ * LEDC_FRACTION / ((double)ledc_divider(requested_hz, period) * period);
        cJSON_AddNumberToObject(out, "timer", output->bank);
    } else {
        const mcpwm_output_t *output = &mcpwm_outputs[channel];
        duty = output->duty;
        period = output->bank->period;
        requested_hz = output->bank->requested_hz;
        hz = (double)output->bank->resolution / period;
        cJSON_AddNumberToObject(out, "timer", output->bank - mcpwm_banks);
    }
    cJSON_AddNumberToObject(out, "hz", hz);
    cJSON_AddNumberToObject(out, "requested_hz", requested_hz);
    cJSON_AddNumberToObject(out, "duty", duty.reported);
    cJSON_AddNumberToObject(out, "actual_duty", (double)duty.ticks * DUTY_SCALE / period);
    cJSON_AddNumberToObject(out, "duty_ticks", duty.ticks);
    cJSON_AddNumberToObject(out, "period_ticks", period);
}

typedef struct {
    TaskHandle_t waiter;
    uint32_t rising;
    uint32_t high;
    uint32_t period;
    unsigned state;
} pwm_capture_t;

static bool IRAM_ATTR pwm_capture_edge(mcpwm_cap_channel_handle_t channel,
                                      const mcpwm_capture_event_data_t *edge, void *user_data)
{
    (void)channel;
    pwm_capture_t *capture = user_data;
    if (capture->state == 0 && edge->cap_edge == MCPWM_CAP_EDGE_POS) {
        capture->rising = edge->cap_value;
        capture->state = 1;
    } else if (capture->state == 1 && edge->cap_edge == MCPWM_CAP_EDGE_NEG) {
        capture->high = edge->cap_value - capture->rising;
        capture->state = 2;
    } else if (capture->state == 2 && edge->cap_edge == MCPWM_CAP_EDGE_POS) {
        capture->period = edge->cap_value - capture->rising;
        capture->state = 3;
        BaseType_t switched = pdFALSE;
        vTaskNotifyGiveFromISR(capture->waiter, &switched);
        return switched == pdTRUE;
    }
    return false;
}

static esp_err_t pwm_capture(int pin, unsigned timeout_ms, uint32_t *resolution, pwm_capture_t *capture)
{
    mcpwm_cap_timer_handle_t timer = NULL;
    mcpwm_cap_channel_handle_t input = NULL;
    const mcpwm_capture_timer_config_t timer_config = {.group_id = 0, .clk_src = MCPWM_CAPTURE_CLK_SRC_XTAL};
    const mcpwm_capture_channel_config_t input_config = {
        .gpio_num = pin, .prescale = 1, .flags.pos_edge = true, .flags.neg_edge = true,
    };
    const mcpwm_capture_event_callbacks_t callbacks = {.on_cap = pwm_capture_edge};
    bool timer_enabled = false;
    bool input_enabled = false;
    capture->waiter = xTaskGetCurrentTaskHandle();
    ulTaskNotifyTake(pdTRUE, 0);
    esp_err_t error = mcpwm_new_capture_timer(&timer_config, &timer);
    if (error == ESP_OK) error = mcpwm_capture_timer_get_resolution(timer, resolution);
    if (error == ESP_OK) error = mcpwm_new_capture_channel(timer, &input_config, &input);
    if (error == ESP_OK) error = mcpwm_capture_channel_register_event_callbacks(input, &callbacks, capture);
    if (error == ESP_OK) {
        error = mcpwm_capture_timer_enable(timer);
        timer_enabled = error == ESP_OK;
    }
    if (error == ESP_OK) error = mcpwm_capture_timer_start(timer);
    if (error == ESP_OK) {
        error = mcpwm_capture_channel_enable(input);
        input_enabled = error == ESP_OK;
    }
    if (error == ESP_OK && !ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(timeout_ms) + 1)) {
        error = ESP_ERR_TIMEOUT;
    }
    if (input_enabled) mcpwm_capture_channel_disable(input);
    if (input) mcpwm_del_capture_channel(input);
    if (timer_enabled) {
        mcpwm_capture_timer_stop(timer);
        mcpwm_capture_timer_disable(timer);
    }
    if (timer) mcpwm_del_capture_timer(timer);
    return error;
}

static void pwm_count_frequency(int pin, int timeout_ms, cJSON *out)
{
    gpio_counter_t counter = {0};
    esp_err_t error = gpio_counter_start(&counter, pin, true, false, 0);
    if (!check(out, error)) return;
    int gate_ms = timeout_ms > 20 ? 20 : timeout_ms;
    int64_t start = esp_timer_get_time();
    vTaskDelay(pdMS_TO_TICKS(gate_ms) + 1);
    int64_t elapsed = esp_timer_get_time() - start;
    error = pcnt_unit_stop(counter.unit);
    int edges = 0;
    if (error == ESP_OK) error = pcnt_unit_get_count(counter.unit, &edges);
    esp_err_t release_error = gpio_counter_stop(&counter);
    if (error == ESP_OK) error = release_error;
    if (error == ESP_OK && edges == 0) error = ESP_ERR_INVALID_RESPONSE;
    if (check(out, error)) {
        cJSON_AddStringToObject(out, "measurement", "counter");
        cJSON_AddNumberToObject(out, "edges", edges);
        cJSON_AddNumberToObject(out, "gate_us", elapsed);
        cJSON_AddNumberToObject(out, "measured_hz", (double)edges * 1000000 / elapsed);
    }
}

static void pwm_measure(bool ledc, int channel, const cJSON *req, cJSON *out)
{
    int timeout = field(req, "timeout", CONTROL_TIMEOUT_MS);
    if (!range(timeout, 1, CONTROL_TIMEOUT_MS)) {
        fail(out, "invalid_argument", "PWM measurement timeout must be 1–1000 ms");
        return;
    }
    const ledc_output_t *ledc_output = ledc ? &ledc_outputs[channel] : NULL;
    const mcpwm_output_t *mcpwm_output = ledc ? NULL : &mcpwm_outputs[channel];
    int pin = ledc ? ledc_output->pin : mcpwm_output->pin;
    uint32_t period = ledc ? UINT32_C(1) << ledc_banks[ledc_output->bank].bits : mcpwm_output->bank->period;
    uint32_t set_ticks = ledc ? ledc_output->duty.ticks : mcpwm_output->duty.ticks;
    if (set_ticks == 0 || set_ticks == period) {
        if (check(out, gpio_input_enable(pin))) {
            int level = gpio_get_level(pin);
            cJSON_AddNumberToObject(out, "level", level);
            cJSON_AddNumberToObject(out, "measured_hz", 0);
            cJSON_AddNumberToObject(out, "measured_duty", level ? DUTY_SCALE : 0);
        }
        return;
    }
    unsigned hz = ledc ? ledc_banks[ledc_output->bank].hz : mcpwm_output->bank->requested_hz;
    if (hz > 20000) {
        pwm_count_frequency(pin, timeout, out);
        return;
    }
    pwm_capture_t capture = {0};
    uint32_t resolution = 0;
    esp_err_t error = pwm_capture(pin, timeout, &resolution, &capture);
    if (error == ESP_OK && (!capture.period || capture.high >= capture.period)) {
        error = ESP_ERR_INVALID_RESPONSE;
    }
    if (check(out, error)) {
        cJSON_AddStringToObject(out, "measurement", "capture");
        cJSON_AddNumberToObject(out, "measured_hz", (double)resolution / capture.period);
        cJSON_AddNumberToObject(out, "measured_duty", (double)capture.high * DUTY_SCALE / capture.period);
    }
}

static void pwm_command(const char *cmd, const cJSON *req, cJSON *out)
{
    const char *engine = string(req, "engine", "");
    bool ledc = equal(engine, "ledc");
    int channel = field(req, "channel", -1);
    if ((!ledc && !equal(engine, "mcpwm")) || !range(channel, 0, (ledc ? SOC_LEDC_CHANNEL_NUM : MCPWM_CHANNELS) - 1)) {
        fail(out, "invalid_argument", "Invalid PWM engine or channel");
        return;
    }
    bool active = ledc ? ledc_outputs[channel].active : mcpwm_outputs[channel].bank != NULL;
    if (equal(cmd, "pwm.measure")) {
        if (active) {
            pwm_measure(ledc, channel, req, out);
        } else {
            fail(out, "invalid_state", "Configure this PWM channel before measuring it");
        }
        return;
    }
    pwm_duty_t duty;
    if (equal(cmd, "pwm.write")) {
        if (!active) {
            fail(out, "invalid_state", "Configure this PWM channel before setting duty");
            return;
        }
        uint32_t period = ledc ? UINT32_C(1) << ledc_banks[ledc_outputs[channel].bank].bits : mcpwm_outputs[channel].bank->period;
        if (!pwm_read_duty(req, out, period, &duty)) return;
        esp_err_t error = ledc ? ledc_output_write(channel, duty) : mcpwm_output_write(&mcpwm_outputs[channel], duty);
        if (check(out, error)) {
            pwm_result(out, ledc, channel);
        }
        return;
    }

    int pin = field(req, "pin", -1);
    int hz = field(req, "hz", -1);
    int bits = field(req, "bits", 12);
    if (!GPIO_IS_VALID_OUTPUT_GPIO(pin) || !range(hz, ledc ? 1 : 3, ledc ? LEDC_MAX_HZ : MCPWM_MAX_HZ) ||
            (ledc && !range(bits, 1, SOC_LEDC_TIMER_BIT_WIDTH))) {
        fail(out, "invalid_argument", "Invalid PWM GPIO, frequency or resolution");
        return;
    }
    uint32_t resolution;
    uint32_t period = ledc ? UINT32_C(1) << bits : mcpwm_period_ticks(hz, &resolution);
    if (ledc) {
        uint64_t divider = ledc_divider(hz, period);
        if (divider < LEDC_FRACTION || divider > LEDC_DIV_MAX) {
            fail(out, "invalid_argument", "Frequency and resolution exceed the LEDC clock divider range");
            return;
        }
    }
    if (!pwm_read_duty(req, out, period, &duty)) return;
    if (active) {
        int same_configuration;
        if (ledc) {
            const ledc_output_t *output = &ledc_outputs[channel];
            const ledc_bank_t *bank = &ledc_banks[output->bank];
            same_configuration = pin == output->pin && hz == bank->hz && bits == bank->bits;
        } else {
            const mcpwm_output_t *output = &mcpwm_outputs[channel];
            same_configuration = pin == output->pin && hz == output->bank->requested_hz;
        }
        if (!same_configuration) {
            fail(out, "invalid_state", "Release this PWM channel before changing its pin, frequency, or resolution");
            return;
        }
        esp_err_t error = ledc ? ledc_output_write(channel, duty) : mcpwm_output_write(&mcpwm_outputs[channel], duty);
        if (check(out, error)) {
            pwm_result(out, ledc, channel);
        }
        return;
    }

    int ledc_bank = ledc ? choose_ledc_bank(hz, bits) : -1;
    mcpwm_bank_t *mcpwm_bank = ledc ? NULL : choose_mcpwm_bank(hz);
    if (ledc_bank == -1 && !mcpwm_bank) {
        fail(out, "resource_busy", "There is no compatible PWM timer available");
        return;
    }
    char owner[16];
    pin_owner(owner, engine, channel);
    if (!claim(out, owner, &pin, 1)) {
        return;
    }
    esp_err_t error = ledc ? ledc_output_start(channel, pin, hz, bits, duty, ledc_bank)
                          : mcpwm_output_start(&mcpwm_outputs[channel], pin, hz, duty, mcpwm_bank);
    if (check(out, error)) {
        pwm_result(out, ledc, channel);
    } else {
        unclaim(owner);
    }
}

static void uart_config_command(int port, const cJSON *req, cJSON *out)
{
    const char *parity = string(req, "parity", "none");
    const char *flow = string(req, "flow", "none");
    int baud = field(req, "baud", 115200);
    int bits = field(req, "data_bits", 8);
    int stop = field(req, "stop_bits", 1);
    int tx = field(req, "tx", -1), rx = field(req, "rx", -1);
    int rts = field(req, "rts", -1), cts = field(req, "cts", -1);
    bool lp = port >= SOC_UART_HP_NUM;
    int fifo_size = UART_HW_FIFO_LEN(port);
    int rx_buffer = field(req, "rx_buffer", 2048);
    int xon = field(req, "rx_xon", fifo_size / 4);
    int xoff = field(req, "rx_xoff", fifo_size / 2);
    bool use_rts = equal(flow, "rts") || equal(flow, "rtscts");
    bool use_cts = equal(flow, "cts") || equal(flow, "rtscts");
    bool software_flow = equal(flow, "xonxoff");
    bool loopback = flag(req, "loopback", false);
    unsigned inversion = (flag(req, "invert_tx", false) ? UART_SIGNAL_TXD_INV : 0) |
                         (flag(req, "invert_rx", false) ? UART_SIGNAL_RXD_INV : 0) |
                         (flag(req, "invert_rts", false) ? UART_SIGNAL_RTS_INV : 0) |
                         (flag(req, "invert_cts", false) ? UART_SIGNAL_CTS_INV : 0);
    if (!range(baud, lp ? UART_LP_BAUD_MIN : UART_HP_BAUD_MIN, UART_BITRATE_MAX)) {
        fail(out, "invalid_argument", lp ? "LP UART baud must be 4883–5000000 at its 20 MHz clock"
                                          : "UART baud must be 77–5000000 at its 80 MHz clock");
        return;
    }
    if (!range(bits, 5, 8) ||
            (stop != 1 && stop != 2 && stop != 15) ||
            (!equal(parity, "none") && !equal(parity, "even") && !equal(parity, "odd")) ||
            (!use_rts && !use_cts && !software_flow && !equal(flow, "none")) ||
            (use_rts != (rts >= 0)) || (use_cts != (cts >= 0)) ||
            (tx < 0 && rx < 0) || (loopback && (use_rts || use_cts || software_flow)) ||
            (software_flow && (tx < 0 || rx < 0))) {
        fail(out, "invalid_argument", "Invalid UART setup. Supply TX or RX, and the pins required for selected flow control");
        return;
    }
    if (!range(rx_buffer, fifo_size + 1, UART_MAX_RX_BUFFER) ||
            !range(xon, 0, fifo_size - 2) || !range(xoff, xon + 1, fifo_size - 1)) {
        fail(out, "invalid_argument", "Invalid UART RX buffer size or software flow thresholds");
        return;
    }
    int pins[] = {tx, rx, rts, cts};
    uint64_t mask = 0;
    for (unsigned i = 0; i < sizeof(pins) / sizeof(*pins); i++) {
        int pin = pins[i];
        if (!range(pin, -1, lp ? 15 : SOC_GPIO_IN_RANGE_MAX)) {
            fail(out, "invalid_argument", lp ? "LP UART requires GPIO 0–15" : "Invalid UART GPIO");
            return;
        }
        if (pin >= 0) {
            mask |= UINT64_C(1) << pin;
        }
    }
    if (uart_ports[port].active) {
        fail(out, "invalid_state", "Release this UART port before changing its configuration");
        return;
    }
    char owner[16];
    pin_owner(owner, "uart", port);
    if (!claim(out, owner, pins, sizeof(pins) / sizeof(*pins))) {
        return;
    }
    const uart_config_t config = {
        .baud_rate = baud, .data_bits = UART_DATA_5_BITS + bits - 5,
        .parity = equal(parity, "even") ? UART_PARITY_EVEN : equal(parity, "odd") ? UART_PARITY_ODD : UART_PARITY_DISABLE,
        .stop_bits = stop == 1 ? UART_STOP_BITS_1 : stop == 2 ? UART_STOP_BITS_2 : UART_STOP_BITS_1_5,
        .flow_ctrl = use_rts && use_cts ? UART_HW_FLOWCTRL_CTS_RTS : use_rts ? UART_HW_FLOWCTRL_RTS : use_cts ? UART_HW_FLOWCTRL_CTS : UART_HW_FLOWCTRL_DISABLE,
        .rx_flow_ctrl_thresh = fifo_size / 2,
        .source_clk = lp ? (uart_sclk_t)LP_UART_SCLK_XTAL_D2 : UART_SCLK_DEFAULT,
    };
    esp_err_t error = uart_driver_install(port, rx_buffer, 0, 0, NULL, 0);
    if (error == ESP_OK) {
        uart_ports[port] = (uart_state_t){
            .active = true, .pin_mask = mask, .rx_buffer = rx_buffer, .inversion = inversion, .software_flow = software_flow,
        };
        error = uart_param_config(port, &config);
        if (error == ESP_OK) error = uart_set_pin(port, tx, rx, rts, cts);
        if (error == ESP_OK) error = uart_set_line_inverse(port, inversion);
        if (error == ESP_OK) error = uart_set_sw_flow_ctrl(port, software_flow, xon, xoff);
        if (error == ESP_OK) error = uart_set_loop_back(port, loopback);
        if (error == ESP_OK && loopback) {
            // A mux change can leave a character in progress before hardware
            // loopback sees the UART's idle level. Allow two longest frames.
            int settle_ms = (24000 + baud - 1) / baud;
            vTaskDelay(pdMS_TO_TICKS(settle_ms) + 1);
            error = uart_flush_input(port);
        }
    }
    if (check(out, error)) {
        uint32_t actual_baud;
        if (uart_get_baudrate(port, &actual_baud) == ESP_OK) {
            cJSON_AddNumberToObject(out, "baud", actual_baud);
        }
        cJSON_AddNumberToObject(out, "rx_buffer", rx_buffer);
        cJSON_AddNumberToObject(out, "inversion", inversion);
        cJSON_AddBoolToObject(out, "software_flow", software_flow);
    } else if (uart_ports[port].active) {
        signals_release(owner);
    } else {
        unclaim(owner);
    }
}

static void uart_status(int port, cJSON *out)
{
    size_t bytes;
    uint32_t baud;
    esp_err_t error = uart_get_buffered_data_len(port, &bytes);
    if (error == ESP_OK) error = uart_get_baudrate(port, &baud);
    if (!check(out, error)) return;
    cJSON_AddNumberToObject(out, "baud", baud);
    cJSON_AddNumberToObject(out, "rx_buffered", bytes);
    cJSON_AddNumberToObject(out, "rx_buffer", uart_ports[port].rx_buffer);
    cJSON_AddNumberToObject(out, "inversion", uart_ports[port].inversion);
    cJSON_AddBoolToObject(out, "software_flow", uart_ports[port].software_flow);
    cJSON_AddBoolToObject(out, "tx_idle", uart_wait_tx_done(port, 0) == ESP_OK);
}

static int read_uart(int port, uint8_t *data, int length, int timeout)
{
    int received = 0;
    int64_t deadline = esp_timer_get_time() + timeout * 1000;
    do {
        int count = uart_read_bytes(port, data + received, length - received, 0);
        if (count < 0) {
            return count;
        }
        received += count;
        if (received == length || esp_timer_get_time() >= deadline) {
            break;
        }
        vTaskDelay(1);
    } while (true);
    return received;
}

static void uart_command(const char *cmd, const cJSON *req, cJSON *out)
{
    int port = field(req, "port", -1);
    int timeout = field(req, "timeout", 200);
    if (!range(port, 1, UART_NUM_MAX - 1) || !range(timeout, 0, CONTROL_TIMEOUT_MS)) {
        fail(out, "invalid_argument", "Use UART1–4 or LP UART (5); timeout must be 0–1000 ms");
        return;
    }
    if (equal(cmd, "uart.config")) {
        uart_config_command(port, req, out);
        return;
    }
    if (!uart_ports[port].active) {
        fail(out, "invalid_state", "Configure the UART port first");
        return;
    }
    if (equal(cmd, "uart.status")) {
        uart_status(port, out);
        return;
    }
    if (equal(cmd, "uart.flush")) {
        check(out, uart_flush_input(port));
        return;
    }
    if (equal(cmd, "uart.drain")) {
        TickType_t ticks = timeout ? pdMS_TO_TICKS(timeout) + 1 : 0;
        check(out, uart_wait_tx_done(port, ticks));
        return;
    }
    uint8_t data[UART_DATA_LIMIT];
    if (equal(cmd, "uart.read")) {
        int requested = field(req, "length", -1);
        if (!range(requested, 1, sizeof(data))) {
            fail(out, "invalid_argument", "UART read length must be 1–512 bytes");
            return;
        }
        int length = read_uart(port, data, requested, timeout);
        if (check(out, length < 0 ? ESP_FAIL : ESP_OK)) {
            add_hex(out, "data", data, length);
            cJSON_AddNumberToObject(out, "length", length);
        }
        return;
    }
    int length = read_hex(req, "data", data, sizeof(data));
    if (length < 1) {
        fail(out, "invalid_argument", "UART write requires 1–512 bytes of hex data");
        return;
    }
    int written = 0;
    int64_t deadline = esp_timer_get_time() + timeout * 1000;
    do {
        int count = uart_tx_chars(port, (const char *)data + written, length - written);
        if (count < 0) {
            check(out, ESP_FAIL);
            return;
        }
        written += count;
        if (written == length || esp_timer_get_time() >= deadline) {
            break;
        }
        vTaskDelay(1);
    } while (esp_timer_get_time() < deadline);
    cJSON_AddNumberToObject(out, "written", written);
    cJSON_AddBoolToObject(out, "complete", written == length);
}

esp_err_t signals_release(const char *owner)
{
    int channel;
    esp_err_t error = ESP_OK;
    if (parse_owner(owner, "gpio", SOC_GPIO_PIN_COUNT, &channel) && gpio_use[channel] != GPIO_UNUSED) {
        error = gpio_counter_stop(&gpio_counters[channel]);
        if (error == ESP_OK) {
            gpio_use[channel] = GPIO_UNUSED;
            gpio_set_drive_capability(channel, GPIO_DRIVE_CAP_DEFAULT);
        }
    } else if (parse_owner(owner, "ledc", SOC_LEDC_CHANNEL_NUM, &channel) && ledc_outputs[channel].active) {
        error = ledc_output_stop(channel);
    } else if (parse_owner(owner, "mcpwm", MCPWM_CHANNELS, &channel) && mcpwm_outputs[channel].bank) {
        error = mcpwm_output_stop(&mcpwm_outputs[channel]);
    } else if (parse_owner(owner, "uart", UART_NUM_MAX, &channel) && uart_ports[channel].active) {
        error = uart_driver_delete(channel);
        if (error == ESP_OK) {
            // ESP-IDF 6.1 uses a 32-bit temporary mask in UART pin release.
            esp_gpio_revoke(uart_ports[channel].pin_mask & (UINT64_MAX << 32));
            uart_ports[channel] = (uart_state_t){0};
        }
    } else {
        return ESP_ERR_NOT_FOUND;
    }
    if (error == ESP_OK) {
        unclaim(owner);
    }
    return error;
}

bool signals_command(const char *cmd, const cJSON *req, cJSON *out)
{
    if (equal(cmd, "gpio.read_many") || equal(cmd, "gpio.write_many")) {
        gpio_batch(equal(cmd, "gpio.write_many"), req, out);
    } else if (equal(cmd, "gpio.config") || equal(cmd, "gpio.write") || equal(cmd, "gpio.read") ||
               equal(cmd, "gpio.counter") || equal(cmd, "gpio.counter_config")) {
        gpio_command(cmd, req, out);
    } else if (equal(cmd, "adc.read")) {
        adc_read_command(req, out);
    } else if (equal(cmd, "adc.capture")) {
        adc_capture_command(req, out);
    } else if (equal(cmd, "pwm.config") || equal(cmd, "pwm.write") || equal(cmd, "pwm.measure")) {
        pwm_command(cmd, req, out);
    } else if (equal(cmd, "uart.config") || equal(cmd, "uart.read") || equal(cmd, "uart.write") ||
               equal(cmd, "uart.flush") || equal(cmd, "uart.drain") || equal(cmd, "uart.status")) {
        uart_command(cmd, req, out);
    } else {
        return false;
    }
    return true;
}

void signals_caps(cJSON *out)
{
    cJSON_AddNumberToObject(out, "ledc_max_hz", LEDC_MAX_HZ);
    cJSON_AddNumberToObject(out, "mcpwm_max_hz", MCPWM_MAX_HZ);
    cJSON_AddNumberToObject(out, "ledc_max_bits", SOC_LEDC_TIMER_BIT_WIDTH);
    const int drive_strengths[] = {0, 1, 2, 3};
    cJSON_AddItemToObject(out, "gpio_drive", cJSON_CreateIntArray(drive_strengths, 4));
    cJSON_AddBoolToObject(out, "gpio_batch", true);
    cJSON_AddBoolToObject(out, "gpio_edge_counter", true);
    cJSON_AddNumberToObject(out, "gpio_counter_filter_max_ns", GPIO_PCNT_MAX_GLITCH_NS);
    cJSON_AddBoolToObject(out, "adc_capture", true);
    cJSON_AddNumberToObject(out, "adc_capture_min_hz", SOC_ADC_SAMPLE_FREQ_THRES_LOW);
    cJSON_AddNumberToObject(out, "adc_capture_max_hz", SOC_ADC_SAMPLE_FREQ_THRES_HIGH);
    cJSON_AddNumberToObject(out, "adc_capture_max_samples", ADC_MAX_CAPTURE_SAMPLES);
    cJSON_AddNumberToObject(out, "uart_rx_buffer_max", UART_MAX_RX_BUFFER);
    cJSON_AddNumberToObject(out, "uart_hp_baud_min", UART_HP_BAUD_MIN);
    cJSON_AddNumberToObject(out, "uart_lp_baud_min", UART_LP_BAUD_MIN);
    cJSON_AddNumberToObject(out, "uart_baud_max", UART_BITRATE_MAX);
    cJSON_AddBoolToObject(out, "uart_inversion", true);
    cJSON_AddBoolToObject(out, "uart_xonxoff", true);
    cJSON_AddBoolToObject(out, "pwm_raw_ticks", true);
    cJSON_AddBoolToObject(out, "pwm_high_speed_measure", true);
}
