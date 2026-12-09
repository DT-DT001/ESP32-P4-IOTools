#include "control.h"

#include <errno.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/i2c_slave.h"
#include "driver/rtc_io.h"
#include "driver/spi_master.h"
#include "driver/spi_slave.h"
#include "esp_attr.h"
#include "esp_heap_caps.h"
#include "esp_rom_gpio.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "soc/gpio_sig_map.h"

enum {
    BUS_BYTES = 512,
    MAX_I2C_JOBS = 8,
    I2C_RX_FRAMES = 4,
    I2C_PORT_COUNT = 3,
    SPI_MAX_BYTES = 6144,
    SPI_DEFAULT_BYTES = 512,
    SPI_HW_MAX_BYTES = 32767,
    SPI_QUEUE_DEPTH = 4,
    SPI_MAX_QUEUE = 8,
    SPI_MAX_CS = 6,
    SPI_DMA_ALIGNMENT = 64,
};

typedef struct {
    size_t size;
    uint8_t bytes[BUS_BYTES];
} i2c_frame_t;

typedef struct {
    i2c_master_bus_handle_t master;
    i2c_master_dev_handle_t device;
    i2c_slave_dev_handle_t slave;
    uint32_t hz;
    uint32_t scl_wait_us;
    int sda;
    int scl;
    int address;
    int address_bits;
    bool pullup;
    bool broadcast;
    unsigned transfers;
    unsigned errors;
    unsigned probes;
    TaskHandle_t worker;
    SemaphoreHandle_t slave_lock;
    unsigned read_index;
    unsigned frames;
    unsigned dropped;
    unsigned read_requests;
    i2c_frame_t received[I2C_RX_FRAMES];
} i2c_state_t;

typedef struct {
    spi_slave_transaction_t transaction;
    size_t bits;
    bool used;
    uint8_t *tx;
    uint8_t *rx;
} spi_slot_t;

typedef struct {
    spi_device_handle_t handle;
    bool half_duplex;
    bool three_wire;
    bool cs_high;
    bool lsb;
    int frequency_khz;
    int requested_hz;
    int cs;
    int mode;
} spi_target_t;

typedef struct {
    spi_target_t devices[SPI_MAX_CS];
    bool master_bus;
    bool slave;
    bool loopback;
    int mode;
    bool lsb;
    int data_lines;
    int max_bytes;
    unsigned queue_depth;
    size_t dma_stride;
    uint8_t *dma_buffers;
    int mosi;
    int miso;
    int sclk;
    int cs;
    int peer;
    unsigned pending;
    atomic_bool armed;
    spi_slot_t *slots;
} spi_state_t;

static i2c_state_t i2c[I2C_PORT_COUNT];
static const char *const i2c_owners[] = {"i2c:0", "i2c:1", "i2c:2"};
static spi_state_t spi[2];
static portMUX_TYPE i2c_events_lock = portMUX_INITIALIZER_UNLOCKED;

static int milliseconds(const cJSON *req, int fallback)
{
    return field(req, "timeout", fallback);
}

static TickType_t milliseconds_to_ticks(unsigned timeout)
{
    return (timeout * configTICK_RATE_HZ + 999) / 1000;
}

static bool require_range(cJSON *out, const char *name, int value, int min, int max)
{
    if (value >= min && value <= max) {
        return true;
    }
    char message[112];
    snprintf(message, sizeof(message), "%s must be in the range %d–%d", name, min, max);
    fail(out, "INVALID_ARGUMENT", message);
    return false;
}

static bool parse_role(const cJSON *req, cJSON *out, bool *slave)
{
    const char *role = string(req, "role", "master");
    if (strcmp(role, "master") == 0 || strcmp(role, "slave") == 0) {
        *slave = strcmp(role, "slave") == 0;
        return true;
    }
    fail(out, "INVALID_ARGUMENT", "role must be master or slave");
    return false;
}

static i2c_addr_bit_len_t address_type(int bits)
{
    return bits == 10 ? I2C_ADDR_BIT_LEN_10 : I2C_ADDR_BIT_LEN_7;
}

static bool validate_i2c_address(cJSON *out, int address, int bits)
{
    if (bits != 7 && bits != 10) {
        fail(out, "INVALID_ARGUMENT", "address_bits must be 7 or 10");
        return false;
    }
    return require_range(out, "address", address, 0, (1 << bits) - 1);
}

static int optional_data(const cJSON *req, uint8_t *data, size_t capacity)
{
    return cJSON_GetObjectItemCaseSensitive(req, "data") ? read_hex(req, "data", data, capacity) : 0;
}

static bool IRAM_ATTR i2c_received(i2c_slave_dev_handle_t handle,
                                   const i2c_slave_rx_done_event_data_t *event, void *context)
{
    (void)handle;
    i2c_state_t *state = context;
    portENTER_CRITICAL_ISR(&i2c_events_lock);
    if (state->frames == I2C_RX_FRAMES) {
        state->dropped++;
    } else {
        unsigned index = (state->read_index + state->frames) % I2C_RX_FRAMES;
        i2c_frame_t *frame = &state->received[index];
        frame->size = event->length < sizeof(frame->bytes) ? event->length : sizeof(frame->bytes);
        memcpy(frame->bytes, event->buffer, frame->size);
        state->frames++;
    }
    portEXIT_CRITICAL_ISR(&i2c_events_lock);
    return false;
}

static bool IRAM_ATTR i2c_requested(i2c_slave_dev_handle_t handle,
                                    const i2c_slave_request_event_data_t *event, void *context)
{
    (void)handle;
    (void)event;
    i2c_state_t *state = context;
    portENTER_CRITICAL_ISR(&i2c_events_lock);
    state->read_requests++;
    portEXIT_CRITICAL_ISR(&i2c_events_lock);

    BaseType_t woke = pdFALSE;
    vTaskNotifyGiveFromISR(state->worker, &woke);
    return woke == pdTRUE;
}

static void i2c_release_stretch(void *context)
{
    i2c_state_t *state = context;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        xSemaphoreTake(state->slave_lock, portMAX_DELAY);
        if (state->slave) {
            // The driver clears address-match clock stretching on write, including a
            // zero-length write when the desktop has already queued the response.
            const uint8_t empty = 0;
            uint32_t written;
            i2c_slave_write(state->slave, &empty, 0, &written, 20);
        }
        xSemaphoreGive(state->slave_lock);
    }
}

static esp_err_t i2c_delete(i2c_state_t *state)
{
    if (state->slave) {
        xSemaphoreTake(state->slave_lock, portMAX_DELAY);
        esp_err_t result = i2c_del_slave_device(state->slave);
        if (result == ESP_OK) {
            state->slave = NULL;
            portENTER_CRITICAL(&i2c_events_lock);
            state->frames = 0;
            state->read_index = 0;
            state->dropped = 0;
            state->read_requests = 0;
            portEXIT_CRITICAL(&i2c_events_lock);
        }
        xSemaphoreGive(state->slave_lock);
        return result;
    }
    if (!state->master) {
        return ESP_ERR_NOT_FOUND;
    }
    if (state->device) {
        esp_err_t result = i2c_master_bus_rm_device(state->device);
        if (result != ESP_OK) {
            return result;
        }
        state->device = NULL;
    }
    esp_err_t result = i2c_del_master_bus(state->master);
    if (result == ESP_OK) {
        state->master = NULL;
    }
    return result;
}

static esp_err_t i2c_set_slave(i2c_state_t *state, int port, int sda, int scl, bool pullup,
                               int address, int address_bits, bool broadcast)
{
    if (!state->slave_lock) {
        state->slave_lock = xSemaphoreCreateMutex();
        if (!state->slave_lock) {
            return ESP_ERR_NO_MEM;
        }
    }
    if (!state->worker && xTaskCreate(i2c_release_stretch, "i2c_stretch", 3072, state,
                                     configMAX_PRIORITIES - 3, &state->worker) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    i2c_slave_config_t config = {
        .i2c_port = port,
        .sda_io_num = sda,
        .scl_io_num = scl,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .receive_buf_depth = BUS_BYTES,
        .send_buf_depth = BUS_BYTES * 2,
        .slave_addr = address,
        .addr_bit_len = address_type(address_bits),
        .flags.enable_internal_pullup = pullup,
        .flags.broadcast_en = broadcast,
    };
    i2c_slave_event_callbacks_t callbacks = {
        .on_request = i2c_requested,
        .on_receive = i2c_received,
    };
    xSemaphoreTake(state->slave_lock, portMAX_DELAY);
    esp_err_t result = i2c_new_slave_device(&config, &state->slave);
    if (result == ESP_OK) {
        result = i2c_slave_register_event_callbacks(state->slave, &callbacks, state);
    }
    xSemaphoreGive(state->slave_lock);
    return result;
}

static void i2c_configure(int port, const char *owner, const cJSON *req, cJSON *out)
{
    i2c_state_t *state = &i2c[port];
    bool slave;
    if (!parse_role(req, out, &slave)) {
        return;
    }
    if (state->slave || state->master) {
        fail(out, "BUSY", "release the I2C port before changing its configuration");
        return;
    }
    bool low_power = port == LP_I2C_NUM_0;
    if (low_power && slave) {
        fail(out, "NOT_SUPPORTED", "LP I2C supports the master role only");
        return;
    }
    int sda = field(req, "sda", -1);
    int scl = field(req, "scl", -1);
    int hz = field(req, "hz", 100000);
    int scl_wait_us = field(req, "scl_wait_us", 0);
    int address = field(req, "address", 0x42);
    int address_bits = field(req, "address_bits", 7);
    bool pullup = flag(req, "pullup", true);
    bool broadcast = flag(req, "broadcast", false);
    if (!require_range(out, "sda", sda, 0, low_power ? 15 : 54) ||
        !require_range(out, "scl", scl, 0, low_power ? 15 : 54)) {
        return;
    }
    if (slave) {
        if (!validate_i2c_address(out, address, address_bits)) {
            return;
        }
        if (broadcast && address_bits == 10) {
            fail(out, "INVALID_ARGUMENT", "I2C general call requires a 7-bit slave address");
            return;
        }
    } else if (!require_range(out, "hz", hz, 1000, low_power ? 100000 : 400000) ||
               !require_range(out, "scl_wait_us", scl_wait_us, 0, 100000)) {
        return;
    }
    const int pins[] = {sda, scl};
    if (!claim(out, owner, pins, 2)) {
        return;
    }

    esp_err_t result;
    if (slave) {
        result = i2c_set_slave(state, port, sda, scl, pullup, address, address_bits, broadcast);
    } else {
        i2c_master_bus_config_t config = {
            .i2c_port = port,
            .sda_io_num = sda,
            .scl_io_num = scl,
            .clk_source = I2C_CLK_SRC_DEFAULT,
            .glitch_ignore_cnt = 7,
            .flags.enable_internal_pullup = pullup,
        };
        if (low_power) {
            config.lp_source_clk = LP_I2C_SCLK_DEFAULT;
        }
        result = i2c_new_master_bus(&config, &state->master);
        if (result == ESP_OK) {
            state->hz = hz;
            state->scl_wait_us = scl_wait_us;
        }
    }
    if (!check(out, result)) {
        esp_err_t cleanup = i2c_delete(state);
        if (cleanup == ESP_OK || cleanup == ESP_ERR_NOT_FOUND) {
            unclaim(owner);
        }
        return;
    }
    state->sda = sda;
    state->scl = scl;
    state->pullup = pullup;
    state->address = address;
    state->address_bits = address_bits;
    state->broadcast = broadcast;
    state->transfers = 0;
    state->errors = 0;
    state->probes = 0;
    cJSON_AddStringToObject(out, "owner", owner);
    cJSON_AddStringToObject(out, "role", slave ? "slave" : "master");
    cJSON_AddBoolToObject(out, "low_power", low_power);
}

static esp_err_t i2c_create_device(i2c_state_t *state, int address, int address_bits, bool ack_check)
{
    if (state->device) {
        esp_err_t result = i2c_master_bus_rm_device(state->device);
        if (result != ESP_OK) {
            return result;
        }
        state->device = NULL;
    }
    const i2c_device_config_t config = {
        .device_address = address,
        .dev_addr_length = address_type(address_bits),
        .scl_speed_hz = state->hz,
        .scl_wait_us = state->scl_wait_us,
        .flags.disable_ack_check = !ack_check,
    };
    return i2c_master_bus_add_device(state->master, &config, &state->device);
}

static esp_err_t i2c_finish_device(i2c_state_t *state, esp_err_t operation)
{
    esp_err_t cleanup = i2c_master_bus_rm_device(state->device);
    if (cleanup == ESP_OK) {
        state->device = NULL;
    }
    return operation == ESP_OK ? cleanup : operation;
}

static bool i2c_result(i2c_state_t *state, cJSON *out, esp_err_t result)
{
    state->transfers++;
    if (result != ESP_OK) {
        state->errors++;
    }
    return check(out, result);
}

static void i2c_address10(int address, uint8_t *write, uint8_t *read)
{
    write[0] = 0xf0 | ((address >> 7) & 0x06);
    write[1] = address & 0xff;
    *read = write[0] | 1;
}

static esp_err_t i2c_probe10(i2c_state_t *state, int address, int timeout)
{
    uint8_t bytes[2], ignore;
    i2c_address10(address, bytes, &ignore);
    i2c_operation_job_t jobs[] = {
        {.command = I2C_MASTER_CMD_START},
        {.command = I2C_MASTER_CMD_WRITE, .write = {.ack_check = true, .data = bytes, .total_bytes = 2}},
        {.command = I2C_MASTER_CMD_STOP},
    };
    return i2c_master_execute_defined_operations(state->device, jobs, sizeof(jobs) / sizeof(jobs[0]), timeout);
}

static void i2c_scan(i2c_state_t *state, const cJSON *req, cJSON *out)
{
    int bits = field(req, "address_bits", 7);
    if (bits != 7 && bits != 10) {
        fail(out, "INVALID_ARGUMENT", "address_bits must be 7 or 10");
        return;
    }
    int first = field(req, "first", bits == 7 ? 8 : 0);
    int last = field(req, "last", bits == 7 ? 0x77 : 0x7f);
    int timeout = milliseconds(req, 20);
    int maximum = (1 << bits) - 1;
    if (!require_range(out, "first", first, 0, maximum) ||
        !require_range(out, "last", last, first, first + 127 < maximum ? first + 127 : maximum) ||
        !require_range(out, "timeout", timeout, 1, 100)) {
        return;
    }
    bool extended = bits == 10;
    if (extended && !check(out, i2c_create_device(state, I2C_DEVICE_ADDRESS_NOT_USED, 7, true))) {
        return;
    }
    cJSON *addresses = cJSON_AddArrayToObject(out, "addresses");
    esp_err_t result = ESP_OK;
    for (int addr = first; addr <= last; addr++) {
        esp_err_t probe = extended ? i2c_probe10(state, addr, timeout) : i2c_master_probe(state->master, addr, timeout);
        state->probes++;
        if (probe == ESP_OK) {
            cJSON_AddItemToArray(addresses, cJSON_CreateNumber(addr));
        } else if (probe != ESP_ERR_NOT_FOUND && (!extended || probe != ESP_ERR_INVALID_RESPONSE)) {
            result = probe;
            break;
        }
    }
    if (extended) {
        result = i2c_finish_device(state, result);
    }
    if (result != ESP_OK) {
        state->errors++;
    }
    check(out, result);
}

static esp_err_t i2c_transfer10(i2c_state_t *state, int address, bool ack_check,
                                const uint8_t *data, size_t size, uint8_t *rx, size_t length, int timeout)
{
    uint8_t tx[BUS_BYTES + 2], header;
    i2c_address10(address, tx, &header);
    memcpy(tx + 2, data, size);
    i2c_operation_job_t jobs[MAX_I2C_JOBS] = {
        {.command = I2C_MASTER_CMD_START},
        {.command = I2C_MASTER_CMD_WRITE, .write = {.ack_check = ack_check, .data = tx, .total_bytes = size + 2}},
    };
    size_t count = 2;
    if (length) {
        jobs[count++] = (i2c_operation_job_t){.command = I2C_MASTER_CMD_START};
        jobs[count++] = (i2c_operation_job_t){
            .command = I2C_MASTER_CMD_WRITE, .write = {.ack_check = ack_check, .data = &header, .total_bytes = 1},
        };
        if (length > 1) {
            jobs[count++] = (i2c_operation_job_t){
                .command = I2C_MASTER_CMD_READ, .read = {.ack_value = I2C_ACK_VAL, .data = rx, .total_bytes = length - 1},
            };
        }
        jobs[count++] = (i2c_operation_job_t){
            .command = I2C_MASTER_CMD_READ, .read = {.ack_value = I2C_NACK_VAL, .data = rx + length - 1, .total_bytes = 1},
        };
    }
    jobs[count++] = (i2c_operation_job_t){.command = I2C_MASTER_CMD_STOP};
    return i2c_master_execute_defined_operations(state->device, jobs, count, timeout);
}

static void i2c_transfer(i2c_state_t *state, const cJSON *req, cJSON *out)
{
    uint8_t tx[BUS_BYTES], rx[BUS_BYTES];
    int size = optional_data(req, tx, sizeof(tx));
    int length = field(req, "length", 0);
    int address = field(req, "address", -1);
    int address_bits = field(req, "address_bits", 7);
    int timeout = milliseconds(req, 200);
    if (size < 0 || (size == 0 && length == 0)) {
        fail(out, "INVALID_ARGUMENT", "provide hex data or a nonzero read length");
        return;
    }
    bool ack_check = flag(req, "ack_check", true);
    if (!require_range(out, "length", length, 0, sizeof(rx)) ||
        !validate_i2c_address(out, address, address_bits) ||
        !require_range(out, "timeout", timeout, 1, 1000) ||
        !check(out, i2c_create_device(state, address_bits == 10 ? I2C_DEVICE_ADDRESS_NOT_USED : address, 7, ack_check))) {
        return;
    }
    esp_err_t result;
    if (address_bits == 10) {
        result = i2c_transfer10(state, address, ack_check, tx, size, rx, length, timeout);
    } else if (length && size) {
        result = i2c_master_transmit_receive(state->device, tx, size, rx, length, timeout);
    } else if (length) {
        result = i2c_master_receive(state->device, rx, length, timeout);
    } else {
        result = i2c_master_transmit(state->device, tx, size, timeout);
    }
    if (i2c_result(state, out, i2c_finish_device(state, result))) {
        add_hex(out, "data", rx, length);
        cJSON_AddNumberToObject(out, "written", size);
    }
}

static bool i2c_add_job(cJSON *out, i2c_operation_job_t *jobs, size_t *count,
                        i2c_operation_job_t job)
{
    if (*count == MAX_I2C_JOBS) {
        fail(out, "INVALID_ARGUMENT", "the I2C sequence exceeds eight hardware jobs");
        return false;
    }
    jobs[(*count)++] = job;
    return true;
}

static void i2c_sequence(i2c_state_t *state, const cJSON *req, cJSON *out)
{
    const cJSON *ops = cJSON_GetObjectItemCaseSensitive(req, "ops");
    int timeout = milliseconds(req, 200);
    if (!cJSON_IsArray(ops) || cJSON_GetArraySize(ops) < 3) {
        fail(out, "INVALID_ARGUMENT", "ops requires start, data operations and stop");
        return;
    }
    if (!require_range(out, "timeout", timeout, 1, 1000)) {
        return;
    }
    uint8_t tx[BUS_BYTES], rx[BUS_BYTES];
    size_t tx_used = 0, rx_used = 0, count = 0;
    i2c_operation_job_t jobs[MAX_I2C_JOBS];
    const cJSON *op;
    cJSON_ArrayForEach(op, ops) {
        const char *name = string(op, "op", "");
        i2c_operation_job_t job = {0};
        if (strcmp(name, "start") == 0) {
            job.command = I2C_MASTER_CMD_START;
        } else if (strcmp(name, "stop") == 0 && op->next == NULL) {
            job.command = I2C_MASTER_CMD_STOP;
        } else if (count && strcmp(name, "write") == 0) {
            int size = optional_data(op, tx + tx_used, sizeof(tx) - tx_used);
            if (size <= 0) {
                fail(out, "INVALID_ARGUMENT", "each I2C write needs hex data and total TX is limited to 512 bytes");
                return;
            }
            job.command = I2C_MASTER_CMD_WRITE;
            job.write.data = tx + tx_used;
            job.write.total_bytes = size;
            job.write.ack_check = flag(op, "ack_check", true);
            tx_used += size;
        } else if (count && strcmp(name, "read") == 0) {
            int length = field(op, "length", 0);
            if (!require_range(out, "read length", length, 1, sizeof(rx) - rx_used)) {
                return;
            }
            bool nack = flag(op, "nack", true);
            const char *next = op->next ? string(op->next, "op", "") : "";
            if (!nack && strcmp(next, "read") != 0) {
                fail(out, "INVALID_ARGUMENT", "the last read byte before stop or restart requires NACK");
                return;
            }
            job.command = I2C_MASTER_CMD_READ;
            job.read.data = rx + rx_used;
            job.read.total_bytes = length;
            job.read.ack_value = I2C_ACK_VAL;
            if (nack && length > 1) {
                job.read.total_bytes--;
                if (!i2c_add_job(out, jobs, &count, job)) {
                    return;
                }
                job.read.data += job.read.total_bytes;
                job.read.total_bytes = 1;
            }
            job.read.ack_value = nack ? I2C_NACK_VAL : I2C_ACK_VAL;
            rx_used += length;
        } else {
            fail(out, "INVALID_ARGUMENT", "I2C sequence requires start, write/read operations, and a final stop");
            return;
        }
        if (!i2c_add_job(out, jobs, &count, job)) {
            return;
        }
    }
    if (jobs[0].command != I2C_MASTER_CMD_START || jobs[count - 1].command != I2C_MASTER_CMD_STOP ||
        tx_used == 0) {
        fail(out, "INVALID_ARGUMENT", "include start, explicit address byte(s) and a final stop");
        return;
    }
    if (!check(out, i2c_create_device(state, I2C_DEVICE_ADDRESS_NOT_USED, 7, true))) {
        return;
    }
    esp_err_t result = i2c_master_execute_defined_operations(state->device, jobs, count, timeout);
    if (i2c_result(state, out, i2c_finish_device(state, result))) {
        add_hex(out, "data", rx, rx_used);
        cJSON_AddNumberToObject(out, "jobs", count);
    }
}

static void i2c_slave_send(i2c_state_t *state, const cJSON *req, cJSON *out)
{
    uint8_t tx[BUS_BYTES];
    int size = optional_data(req, tx, sizeof(tx));
    bool replace = flag(req, "replace", false);
    int timeout = milliseconds(req, 100);
    if (size < 0 || (!replace && size == 0)) {
        fail(out, "INVALID_ARGUMENT", "provide hex data, or set replace to clear pending I2C data");
        return;
    }
    if (!require_range(out, "timeout", timeout, 1, 1000)) {
        return;
    }
    uint32_t written = 0;
    xSemaphoreTake(state->slave_lock, portMAX_DELAY);
    esp_err_t result = replace ? i2c_slave_reset_tx_fifo(state->slave) : ESP_OK;
    if (result == ESP_OK && size) {
        result = i2c_slave_write(state->slave, tx, size, &written, timeout);
    }
    xSemaphoreGive(state->slave_lock);
    if (check(out, result)) {
        cJSON_AddNumberToObject(out, "written", written);
        if (written != (uint32_t)size) {
            fail(out, "QUEUE_FULL", "I2C TX buffer accepted only part of the payload");
        }
    }
}

static unsigned i2c_take_frames(i2c_state_t *state, i2c_frame_t *frames, unsigned limit)
{
    portENTER_CRITICAL(&i2c_events_lock);
    unsigned count = state->frames < limit ? state->frames : limit;
    for (unsigned index = 0; index < count; index++) {
        frames[index] = state->received[state->read_index];
        state->read_index = (state->read_index + 1) % I2C_RX_FRAMES;
        state->frames--;
    }
    portEXIT_CRITICAL(&i2c_events_lock);
    return count;
}

static void i2c_receive_status(i2c_state_t *state, cJSON *out)
{
    portENTER_CRITICAL(&i2c_events_lock);
    unsigned pending = state->frames;
    unsigned dropped = state->dropped;
    unsigned reads = state->read_requests;
    portEXIT_CRITICAL(&i2c_events_lock);

    cJSON_AddNumberToObject(out, "pending", pending);
    cJSON_AddNumberToObject(out, "dropped", dropped);
    cJSON_AddNumberToObject(out, "read_requests", reads);
}

static void i2c_slave_read(i2c_state_t *state, const cJSON *req, cJSON *out)
{
    int limit = field(req, "max_frames", 1);
    if (!require_range(out, "max_frames", limit, 1, I2C_RX_FRAMES)) {
        return;
    }
    i2c_frame_t frames[I2C_RX_FRAMES];
    unsigned count = i2c_take_frames(state, frames, limit);
    add_hex(out, "data", frames[0].bytes, count ? frames[0].size : 0);
    cJSON *array = cJSON_AddArrayToObject(out, "frames");
    for (unsigned index = 0; index < count; index++) {
        static const char digits[] = "0123456789ABCDEF";
        char encoded[BUS_BYTES * 2 + 1];
        const i2c_frame_t *frame = &frames[index];
        for (size_t pos = 0; pos < frame->size; pos++) {
            uint8_t value = frame->bytes[pos];
            encoded[pos * 2] = digits[value >> 4];
            encoded[pos * 2 + 1] = digits[value & 15];
        }
        encoded[frame->size * 2] = '\0';
        cJSON_AddItemToArray(array, cJSON_CreateString(encoded));
    }
    i2c_receive_status(state, out);
}

static void i2c_status(i2c_state_t *state, int port, cJSON *out)
{
    bool low_power = port == LP_I2C_NUM_0;
    cJSON_AddBoolToObject(out, "low_power", low_power);
    cJSON_AddStringToObject(out, "role", state->slave ? "slave" : (state->master ? "master" : "idle"));
    if (!state->master && !state->slave) {
        return;
    }
    cJSON_AddNumberToObject(out, "sda", state->sda);
    cJSON_AddNumberToObject(out, "scl", state->scl);
    cJSON_AddNumberToObject(out, "sda_level", low_power ? (int)rtc_gpio_get_level(state->sda) : gpio_get_level(state->sda));
    cJSON_AddNumberToObject(out, "scl_level", low_power ? (int)rtc_gpio_get_level(state->scl) : gpio_get_level(state->scl));
    cJSON_AddBoolToObject(out, "pullup", state->pullup);
    if (state->master) {
        cJSON_AddNumberToObject(out, "hz", state->hz);
        cJSON_AddNumberToObject(out, "scl_wait_us", state->scl_wait_us);
        cJSON_AddNumberToObject(out, "transfers", state->transfers);
        cJSON_AddNumberToObject(out, "errors", state->errors);
        cJSON_AddNumberToObject(out, "probes", state->probes);
    } else {
        cJSON_AddNumberToObject(out, "address", state->address);
        cJSON_AddNumberToObject(out, "address_bits", state->address_bits);
        cJSON_AddBoolToObject(out, "broadcast", state->broadcast);
        i2c_receive_status(state, out);
    }
}

typedef struct {
    int mosi;
    int miso;
    int sclk;
    int cs;
} spi_inputs_t;

static const spi_inputs_t spi_inputs[] = {
    {SPI2_D_PAD_IN_IDX, SPI2_Q_PAD_IN_IDX, SPI2_CK_PAD_IN_IDX, SPI2_CS_PAD_IN_IDX},
    {SPI3_D_PAD_IN_IDX, SPI3_Q_PAD_IN_IDX, SPI3_CK_PAD_IN_IDX, SPI3_CS_PAD_IN_IDX},
};

static int spi_cs_count(int host)
{
    return host == 2 ? 6 : 3;
}

static unsigned spi_line_mode(int lines)
{
    switch (lines) {
    case 1: return 0;
    case 2: return SPI_TRANS_MODE_DIO;
    case 4: return SPI_TRANS_MODE_QIO;
    case 8: return SPI_TRANS_MODE_OCT;
    default: return UINT32_MAX;
    }
}

static void spi_input(int pin, int signal)
{
    if (pin >= 0) {
        gpio_input_enable(pin);
    }
    esp_rom_gpio_connect_in_signal(pin >= 0 ? pin : GPIO_MATRIX_CONST_ONE_INPUT, signal, false);
}

static void spi_restore_routes(int index)
{
    spi_state_t *state = &spi[index];
    if (state->devices[0].handle) {
        spi_input(state->loopback ? state->mosi : state->miso, spi_inputs[index].miso);
    } else {
        spi_input(state->mosi, spi_inputs[index].mosi);
        spi_input(state->sclk, spi_inputs[index].sclk);
        spi_input(state->cs, spi_inputs[index].cs);
    }
    state->peer = 0;
}

static void spi_unlink(int index)
{
    int peer = spi[index].peer;
    if (peer) {
        spi_restore_routes(index);
        spi_restore_routes(peer - 2);
    }
}

static void IRAM_ATTR spi_armed(spi_slave_transaction_t *transaction)
{
    spi_state_t *state = transaction->user;
    atomic_store_explicit(&state->armed, true, memory_order_relaxed);
}

static void IRAM_ATTR spi_completed(spi_slave_transaction_t *transaction)
{
    spi_state_t *state = transaction->user;
    atomic_store_explicit(&state->armed, false, memory_order_relaxed);
}

static void spi_device_owner(char *owner, int host, int device)
{
    snprintf(owner, 16, "spi:%d:%d", host, device);
}

static esp_err_t spi_remove_target(spi_target_t *target)
{
    if (!target->handle) {
        return ESP_ERR_NOT_FOUND;
    }
    esp_err_t result = spi_bus_remove_device(target->handle);
    if (result == ESP_OK) {
        *target = (spi_target_t){0};
    }
    return result;
}

static void spi_free_slots(spi_state_t *state)
{
    free(state->slots);
    free(state->dma_buffers);
    state->slots = NULL;
    state->dma_buffers = NULL;
}

static bool spi_allocate_slots(spi_state_t *state, unsigned depth, size_t max_bytes)
{
    state->dma_stride = ((max_bytes + SPI_DMA_ALIGNMENT - 1) / SPI_DMA_ALIGNMENT) * SPI_DMA_ALIGNMENT;
    state->slots = calloc(depth, sizeof(*state->slots));
    state->dma_buffers = heap_caps_aligned_calloc(SPI_DMA_ALIGNMENT, depth * 2, state->dma_stride,
                                                  MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    if (!state->slots || !state->dma_buffers) {
        spi_free_slots(state);
        return false;
    }
    for (size_t i = 0; i < depth; i++) {
        state->slots[i].tx = state->dma_buffers + i * 2 * state->dma_stride;
        state->slots[i].rx = state->slots[i].tx + state->dma_stride;
    }
    return true;
}

static esp_err_t spi_delete(int host)
{
    int index = host - 2;
    spi_state_t *state = &spi[index];
    spi_host_device_t hardware = index == 0 ? SPI2_HOST : SPI3_HOST;
    spi_unlink(index);
    if (state->slave) {
        // Isolate the input while disposing of armed descriptors. Their DMA buffers
        // belong to this module and require no per-transaction driver allocations.
        spi_input(-1, spi_inputs[index].cs);
        spi_slave_transaction_t *result;
        while (spi_slave_get_trans_result(hardware, &result, 0) == ESP_OK) {
            ((spi_slot_t *)result)->used = false;
            state->pending--;
        }
        esp_err_t error = spi_slave_free(hardware);
        if (error == ESP_OK) {
            state->slave = false;
            state->pending = 0;
            spi_free_slots(state);
            atomic_store_explicit(&state->armed, false, memory_order_relaxed);
        } else {
            spi_restore_routes(index);
        }
        return error;
    }
    if (!state->master_bus) {
        return ESP_ERR_NOT_FOUND;
    }
    for (int device = spi_cs_count(host) - 1; device >= 0; device--) {
        if (state->devices[device].handle) {
            esp_err_t error = spi_remove_target(&state->devices[device]);
            if (error != ESP_OK) {
                return error;
            }
            if (device) {
                char owner[16];
                spi_device_owner(owner, host, device);
                unclaim(owner);
            }
        }
    }
    esp_err_t error = spi_bus_free(hardware);
    if (error == ESP_OK) {
        state->master_bus = false;
    }
    return error;
}

static bool spi_target_config(const cJSON *req, cJSON *out, int cs, int lines,
                              spi_device_interface_config_t *config)
{
    int hz = field(req, "hz", 1000000);
    int mode = field(req, "mode", 0);
    int input_delay = field(req, "input_delay_ns", 0);
    int cs_setup = field(req, "cs_setup", 0);
    int cs_hold = field(req, "cs_hold", 0);
    bool lsb = flag(req, "lsb", false);
    bool half_duplex = flag(req, "half_duplex", lines > 1);
    bool three_wire = flag(req, "three_wire", false);
    bool cs_high = flag(req, "cs_high", false);
    bool no_dummy = flag(req, "no_dummy", false);

    const char *clock = string(req, "clock_source", "default");
    spi_clock_source_t source = SPI_CLK_SRC_DEFAULT;
    int ceiling = 80000000;
    if (strcmp(clock, "xtal") == 0) {
        source = SPI_CLK_SRC_XTAL;
        ceiling = 40000000;
    } else if (strcmp(clock, "rc_fast") == 0) {
        source = SPI_CLK_SRC_RC_FAST;
        ceiling = 20000000;
    } else if (strcmp(clock, "default") != 0) {
        fail(out, "INVALID_ARGUMENT", "clock_source must be default, xtal or rc_fast");
        return false;
    }
    if (!require_range(out, "hz", hz, 1000, ceiling) ||
        !require_range(out, "mode", mode, 0, 3) ||
        !require_range(out, "input_delay_ns", input_delay, 0, 1000) ||
        !require_range(out, "cs_setup", cs_setup, 0, 16) ||
        !require_range(out, "cs_hold", cs_hold, 0, 16)) {
        return false;
    }
    if (lines > 1 && (!half_duplex || three_wire)) {
        fail(out, "INVALID_ARGUMENT", "dual, quad and octal use half duplex without three-wire mode");
        return false;
    }
    *config = (spi_device_interface_config_t){
        .mode = mode,
        .clock_source = source,
        .clock_speed_hz = hz,
        .spics_io_num = cs,
        .queue_size = 1,
        .input_delay_ns = input_delay,
        .cs_ena_pretrans = cs_setup,
        .cs_ena_posttrans = cs_hold,
        .flags = (lsb ? SPI_DEVICE_BIT_LSBFIRST : 0) |
                 (half_duplex ? SPI_DEVICE_HALFDUPLEX : 0) |
                 (three_wire ? SPI_DEVICE_3WIRE : 0) |
                 (cs_high ? SPI_DEVICE_POSITIVE_CS : 0) |
                 (no_dummy ? SPI_DEVICE_NO_DUMMY : 0),
    };
    return true;
}

static esp_err_t spi_add_target(spi_host_device_t hardware, const spi_device_interface_config_t *config,
                                spi_target_t *target)
{
    esp_err_t result = spi_bus_add_device(hardware, config, &target->handle);
    if (result == ESP_OK) {
        result = spi_device_get_actual_freq(target->handle, &target->frequency_khz);
    }
    if (result == ESP_OK) {
        target->requested_hz = config->clock_speed_hz;
        target->cs = config->spics_io_num;
        target->mode = config->mode;
        target->lsb = (config->flags & SPI_DEVICE_BIT_LSBFIRST) != 0;
        target->half_duplex = (config->flags & SPI_DEVICE_HALFDUPLEX) != 0;
        target->three_wire = (config->flags & SPI_DEVICE_3WIRE) != 0;
        target->cs_high = (config->flags & SPI_DEVICE_POSITIVE_CS) != 0;
    }
    return result;
}

static void spi_target_info(cJSON *out, const spi_target_t *target)
{
    cJSON_AddNumberToObject(out, "requested_hz", target->requested_hz);
    cJSON_AddNumberToObject(out, "actual_hz", target->frequency_khz * 1000);
    cJSON_AddNumberToObject(out, "cs", target->cs);
    cJSON_AddNumberToObject(out, "mode", target->mode);
    cJSON_AddBoolToObject(out, "lsb", target->lsb);
    cJSON_AddBoolToObject(out, "half_duplex", target->half_duplex);
    cJSON_AddBoolToObject(out, "three_wire", target->three_wire);
    cJSON_AddBoolToObject(out, "cs_high", target->cs_high);
}

static void spi_configure(int host, const char *owner, const cJSON *req, cJSON *out)
{
    int index = host - 2;
    spi_state_t *state = &spi[index];
    spi_host_device_t hardware = index == 0 ? SPI2_HOST : SPI3_HOST;
    bool slave;
    if (!parse_role(req, out, &slave)) {
        return;
    }
    if (state->slave || state->master_bus) {
        fail(out, "BUSY", "release the SPI host before changing its configuration");
        return;
    }
    int mosi = field(req, "mosi", -1);
    int miso = field(req, "miso", -1);
    int sclk = field(req, "sclk", -1);
    int cs = field(req, "cs", -1);
    int mode = field(req, "mode", 0);
    bool lsb = flag(req, "lsb", false);
    int lines = field(req, "data_lines", 1);
    int max_bytes = field(req, "max_bytes", SPI_DEFAULT_BYTES);
    int depth = field(req, "queue_depth", SPI_QUEUE_DEPTH);
    bool half_duplex = flag(req, "half_duplex", lines > 1);
    bool three_wire = flag(req, "three_wire", false);
    bool cs_high = flag(req, "cs_high", false);
    bool loopback = flag(req, "loopback", false);
    if (!require_range(out, "mosi", mosi, -1, 54) ||
        !require_range(out, "miso", miso, -1, 54) ||
        !require_range(out, "sclk", sclk, 0, 54) ||
        !require_range(out, "cs", cs, slave ? 0 : -1, 54) ||
        !require_range(out, "mode", mode, 0, 3) ||
        !require_range(out, "max_bytes", max_bytes, 1, SPI_MAX_BYTES) ||
        !require_range(out, "queue_depth", depth, 1, SPI_MAX_QUEUE)) {
        return;
    }
    if (spi_line_mode(lines) == UINT32_MAX || (lines == 8 && host != 2) || (slave && lines != 1)) {
        fail(out, "NOT_SUPPORTED", "SPI2 master supports 1/2/4/8 data lines, SPI3 master 1/2/4 and slaves one per direction");
        return;
    }
    if (mosi < 0 && miso < 0) {
        fail(out, "INVALID_ARGUMENT", "configure at least one SPI data line");
        return;
    }
    if (slave && (half_duplex || three_wire || cs_high || loopback)) {
        fail(out, "INVALID_ARGUMENT", "this SPI slave uses four-wire, active-low CS, full duplex mode");
        return;
    }
    if (three_wire && (!half_duplex || mosi < 0 || miso != -1)) {
        fail(out, "INVALID_ARGUMENT", "three-wire mode requires half_duplex, a MOSI pin and miso=-1");
        return;
    }
    if (loopback && (half_duplex || mosi < 0 || miso != -1)) {
        fail(out, "INVALID_ARGUMENT", "loopback requires full duplex, a MOSI pin and miso=-1");
        return;
    }
    spi_device_interface_config_t device_config;
    if (!slave && !spi_target_config(req, out, cs, lines, &device_config)) {
        return;
    }
    if (lines > 1 && (mosi == -1 || miso == -1)) {
        fail(out, "INVALID_ARGUMENT", "dual, quad and octal require both IO0 (MOSI) and IO1 (MISO)");
        return;
    }
    static const char *const extra_line_names[] = {"io2", "io3", "io4", "io5", "io6", "io7"};
    int pins[] = {mosi, miso, sclk, cs, -1, -1, -1, -1, -1, -1};
    for (int index_line = 2; index_line < 8; index_line++) {
        const char *name = extra_line_names[index_line - 2];
        int pin = field(req, name, -1);
        if (!require_range(out, name, pin, index_line < lines ? 0 : -1, index_line < lines ? 54 : -1)) {
            return;
        }
        pins[index_line + 2] = pin;
    }
    if (!claim(out, owner, pins, sizeof(pins) / sizeof(pins[0]))) {
        return;
    }
    const spi_bus_config_t config = {
        .mosi_io_num = mosi,
        .miso_io_num = miso,
        .sclk_io_num = sclk,
        .quadwp_io_num = pins[4],
        .quadhd_io_num = pins[5],
        .data4_io_num = pins[6],
        .data5_io_num = pins[7],
        .data6_io_num = pins[8],
        .data7_io_num = pins[9],
        .max_transfer_sz = (max_bytes + SPI_DMA_ALIGNMENT - 1) / SPI_DMA_ALIGNMENT * SPI_DMA_ALIGNMENT,
        .flags = (loopback ? SPICOMMON_BUSFLAG_GPIO_PINS : 0) |
                 (lines == 8 ? SPICOMMON_BUSFLAG_OCTAL : lines == 4 ? SPICOMMON_BUSFLAG_QUAD :
                  lines == 2 ? SPICOMMON_BUSFLAG_DUAL : 0),
    };
    esp_err_t result;
    if (slave) {
        const spi_slave_interface_config_t slave_config = {
            .spics_io_num = cs,
            .flags = lsb ? SPI_SLAVE_BIT_LSBFIRST : 0,
            .queue_size = depth,
            .mode = mode,
            .post_setup_cb = spi_armed,
            .post_trans_cb = spi_completed,
        };
        result = spi_allocate_slots(state, depth, max_bytes) ?
            spi_slave_initialize(hardware, &config, &slave_config, SPI_DMA_CH_AUTO) : ESP_ERR_NO_MEM;
        if (result == ESP_OK) {
            state->slave = true;
        } else {
            spi_free_slots(state);
        }
    } else {
        result = spi_bus_initialize(hardware, &config, SPI_DMA_CH_AUTO);
        if (result == ESP_OK) {
            state->master_bus = true;
            result = spi_add_target(hardware, &device_config, &state->devices[0]);
        }
        if (result == ESP_OK && loopback) {
            spi_input(mosi, spi_inputs[index].miso);
        }
    }
    if (!check(out, result)) {
        esp_err_t cleanup = spi_delete(host);
        if (cleanup == ESP_OK || cleanup == ESP_ERR_NOT_FOUND) {
            unclaim(owner);
        }
        return;
    }
    state->mosi = mosi;
    state->miso = miso;
    state->sclk = sclk;
    state->cs = cs;
    state->data_lines = lines;
    state->max_bytes = max_bytes;
    state->queue_depth = depth;
    state->mode = mode;
    state->lsb = lsb;
    state->loopback = loopback;
    cJSON_AddStringToObject(out, "owner", owner);
    cJSON_AddStringToObject(out, "role", slave ? "slave" : "master");
    cJSON_AddNumberToObject(out, "max_bytes", max_bytes);
    cJSON_AddNumberToObject(out, "data_lines", lines);
    if (!slave) {
        spi_target_info(out, &state->devices[0]);
    }
}

static void spi_configure_device(int host, spi_host_device_t hardware, spi_state_t *state,
                                 const cJSON *req, cJSON *out)
{
    int id = field(req, "device", -1);
    int cs = field(req, "cs", -1);
    if (!require_range(out, "device", id, 1, spi_cs_count(host) - 1) ||
        !require_range(out, "cs", cs, 0, 54)) {
        return;
    }
    spi_target_t *target = &state->devices[id];
    if (target->handle) {
        fail(out, "BUSY", "release this SPI device before changing its configuration");
        return;
    }
    spi_device_interface_config_t config;
    if (!spi_target_config(req, out, cs, state->data_lines, &config)) {
        return;
    }
    if ((config.flags & SPI_DEVICE_3WIRE) && (!(config.flags & SPI_DEVICE_HALFDUPLEX) ||
                                              state->mosi < 0 || state->miso != -1)) {
        fail(out, "INVALID_ARGUMENT", "three-wire mode requires half_duplex, a MOSI pin and miso=-1");
        return;
    }
    char owner[16];
    spi_device_owner(owner, host, id);
    if (!claim(out, owner, &cs, 1)) {
        return;
    }
    esp_err_t result = spi_add_target(hardware, &config, target);
    if (!check(out, result)) {
        esp_err_t cleanup = spi_remove_target(target);
        if (cleanup == ESP_OK || cleanup == ESP_ERR_NOT_FOUND) {
            unclaim(owner);
        }
        return;
    }
    cJSON_AddNumberToObject(out, "device", id);
    cJSON_AddStringToObject(out, "owner", owner);
    spi_target_info(out, target);
}

static bool spi_number(const cJSON *req, cJSON *out, const char *key, int bits, uint64_t *value)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(req, key);
    *value = 0;
    if (item && cJSON_IsString(item)) {
        const char *input = item->valuestring;
        if (input[0] == '0' && (input[1] == 'x' || input[1] == 'X')) {
            input += 2;
        }
        char *end;
        errno = 0;
        unsigned long long parsed = strtoull(input, &end, 16);
        if (input[0] == '\0' || strspn(input, "0123456789abcdefABCDEF") != strlen(input) ||
            errno || *end) {
            fail(out, "INVALID_ARGUMENT", "SPI command and address strings must contain hex digits");
            return false;
        }
        *value = parsed;
    } else if (item) {
        if (!cJSON_IsNumber(item) || item->valuedouble < 0 || item->valuedouble > 9007199254740991.0 ||
            (double)(uint64_t)item->valuedouble != item->valuedouble) {
            fail(out, "INVALID_ARGUMENT", "use a nonnegative integer or a hex string for SPI command and address");
            return false;
        }
        *value = (uint64_t)item->valuedouble;
    }
    if (bits < 64 && *value >= (UINT64_C(1) << bits)) {
        fail(out, "INVALID_ARGUMENT", "SPI command or address value does not fit the selected bit count");
        return false;
    }
    return true;
}

static void spi_mask_tail(uint8_t *bytes, size_t bits, bool lsb)
{
    unsigned extra = bits % 8;
    if (extra) {
        unsigned mask = lsb ? (1U << extra) - 1 : 0xffU << (8 - extra);
        bytes[bits / 8] &= mask;
    }
}

static void spi_transfer_payload(spi_state_t *state, spi_target_t *target, int device,
                                 const cJSON *req, cJSON *out, uint8_t *tx, uint8_t *rx)
{
    int size = optional_data(req, tx, state->max_bytes);
    int length = field(req, "length", size);
    int command_bits = field(req, "command_bits", 0);
    int address_bits = field(req, "address_bits", 0);
    int dummy_bits = field(req, "dummy_bits", 0);
    int timeout = milliseconds(req, 200);
    int lines = field(req, "lines", state->data_lines);
    unsigned line_flag = spi_line_mode(lines);
    bool command_multi = flag(req, "multiline_command", false);
    bool address_multi = flag(req, "multiline_address", false);
    if (size < 0) {
        fail(out, "INVALID_ARGUMENT", "SPI data must be hex and fit the configured maximum payload");
        return;
    }
    if (line_flag == UINT32_MAX || lines > state->data_lines ||
        (lines > 1 && (!target->half_duplex || target->three_wire))) {
        fail(out, "INVALID_ARGUMENT", "requested data-line mode exceeds this SPI configuration");
        return;
    }
    if (!require_range(out, "length", length, 0, state->max_bytes)) {
        return;
    }
    int tx_bits = field(req, "tx_bits", size * 8);
    int rx_bits = field(req, "rx_bits", length * 8);
    if (!require_range(out, "tx_bits", tx_bits, size ? (size - 1) * 8 + 1 : 0, size * 8) ||
        !require_range(out, "rx_bits", rx_bits, 0, state->max_bytes * 8) ||
        !require_range(out, "command_bits", command_bits, 0, 16) ||
        !require_range(out, "address_bits", address_bits, 0, 64) ||
        !require_range(out, "dummy_bits", dummy_bits, 0, 255) ||
        !require_range(out, "timeout", timeout, 1, 1000)) {
        return;
    }
    if ((command_multi && (lines == 1 || !command_bits)) ||
        (address_multi && (lines == 1 || !address_bits))) {
        fail(out, "INVALID_ARGUMENT", "multiline command/address requires multiple lines and a nonzero phase width");
        return;
    }
    uint64_t command, address;
    if (!spi_number(req, out, "command", command_bits, &command) ||
        !spi_number(req, out, "address", address_bits, &address)) {
        return;
    }
    if (tx_bits + rx_bits + command_bits + address_bits + dummy_bits == 0) {
        fail(out, "INVALID_ARGUMENT", "supply at least one SPI phase");
        return;
    }
    if (state->mosi < 0 && (tx_bits || command_bits || address_bits)) {
        fail(out, "INVALID_ARGUMENT", "a MOSI pin is required for write, command or address phases");
        return;
    }
    if (state->miso < 0 && !target->three_wire && !state->loopback && !state->peer && rx_bits) {
        fail(out, "INVALID_ARGUMENT", "a MISO pin is required for read data");
        return;
    }
    int clock_bits = target->half_duplex ? tx_bits + rx_bits : (tx_bits > rx_bits ? tx_bits : rx_bits);
    int total_bits = clock_bits + command_bits + address_bits + dummy_bits;
    int clocks = (tx_bits + lines - 1) / lines + (rx_bits + lines - 1) / lines;
    if (!target->half_duplex) {
        clocks = clock_bits;
    }
    clocks += (command_multi ? (command_bits + lines - 1) / lines : command_bits) +
              (address_multi ? (address_bits + lines - 1) / lines : address_bits) + dummy_bits;
    if (clocks > target->frequency_khz * timeout) {
        fail(out, "TIMEOUT", "SPI clock and payload length exceed the transaction timeout");
        return;
    }
    spi_mask_tail(tx, tx_bits, target->lsb);
    spi_transaction_ext_t transaction = {
        .base = {
            .flags = SPI_TRANS_VARIABLE_CMD | SPI_TRANS_VARIABLE_ADDR | SPI_TRANS_VARIABLE_DUMMY | line_flag |
                     (command_multi ? SPI_TRANS_MULTILINE_CMD : 0) |
                     (address_multi ? SPI_TRANS_MULTILINE_ADDR : 0),
            .cmd = command,
            .addr = address,
            .length = target->half_duplex ? tx_bits : clock_bits,
            .rxlength = rx_bits,
            .tx_buffer = (tx_bits || (!target->half_duplex && rx_bits && state->mosi >= 0)) ? tx : NULL,
            .rx_buffer = rx_bits ? rx : NULL,
        },
        .command_bits = command_bits,
        .address_bits = address_bits,
        .dummy_bits = dummy_bits,
    };
    if (check(out, spi_device_transmit(target->handle, &transaction.base))) {
        spi_mask_tail(rx, rx_bits, target->lsb);
        add_hex(out, "data", rx, (rx_bits + 7) / 8);
        cJSON_AddNumberToObject(out, "bits", rx_bits);
        cJSON_AddNumberToObject(out, "clock_bits", total_bits);
        cJSON_AddNumberToObject(out, "clock_cycles", clocks);
        cJSON_AddNumberToObject(out, "lines", lines);
        cJSON_AddNumberToObject(out, "device", device);
    }
}

static void spi_transfer(int host, spi_state_t *state, const cJSON *req, cJSON *out)
{
    int device = field(req, "device", 0);
    if (!require_range(out, "device", device, 0, spi_cs_count(host) - 1)) {
        return;
    }
    spi_target_t *target = &state->devices[device];
    if (!target->handle || (device && state->peer)) {
        fail(out, "INVALID_STATE", "selected SPI device is unconfigured or hidden by an internal host link");
        return;
    }
    size_t capacity = ((state->max_bytes + SPI_DMA_ALIGNMENT - 1) / SPI_DMA_ALIGNMENT) * SPI_DMA_ALIGNMENT;
    uint8_t *buffers = heap_caps_aligned_calloc(SPI_DMA_ALIGNMENT, 2, capacity,
                                               MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    if (!buffers) {
        check(out, ESP_ERR_NO_MEM);
        return;
    }
    spi_transfer_payload(state, target, device, req, out, buffers, buffers + capacity);
    free(buffers);
}

static void spi_slave_status(spi_state_t *state, cJSON *out)
{
    cJSON_AddNumberToObject(out, "pending", state->pending);
    cJSON_AddNumberToObject(out, "queue_depth", state->queue_depth);
    cJSON_AddBoolToObject(out, "armed", atomic_load_explicit(&state->armed, memory_order_relaxed));
}

static void spi_slave_queue(spi_state_t *state, spi_host_device_t hardware,
                            const cJSON *req, cJSON *out)
{
    if (state->pending >= state->queue_depth) {
        fail(out, "QUEUE_FULL", "read completed SPI transactions before queueing more");
        return;
    }
    spi_slot_t *slot = NULL;
    for (size_t index = 0; index < state->queue_depth; index++) {
        if (!state->slots[index].used) {
            slot = &state->slots[index];
            break;
        }
    }
    if (!slot) {
        fail(out, "INVALID_STATE", "could not allocate an SPI queue slot");
        return;
    }
    memset(slot->tx, 0, state->dma_stride);
    memset(slot->rx, 0, state->dma_stride);
    int size = optional_data(req, slot->tx, state->max_bytes);
    if (size < 0) {
        fail(out, "INVALID_ARGUMENT", "SPI data must be hex and fit the configured maximum payload");
        return;
    }
    int length = field(req, "length", size ? size : 1);
    if (!require_range(out, "length", length, 1, state->max_bytes)) {
        return;
    }
    int bits = field(req, "bits", length * 8);
    if (!require_range(out, "bits", bits, size ? (size - 1) * 8 + 1 : 1, state->max_bytes * 8)) {
        return;
    }
    if (size && state->miso == -1) {
        fail(out, "INVALID_ARGUMENT", "a MISO pin is required to queue SPI slave transmit data");
        return;
    }
    // The DMA driver owns the buffers until completion. Use an aligned capacity
    // and let the external master determine the real clocked bit count.
    size_t capacity = ((bits + SPI_DMA_ALIGNMENT * 8 - 1) / (SPI_DMA_ALIGNMENT * 8)) * SPI_DMA_ALIGNMENT;
    slot->bits = bits;
    spi_mask_tail(slot->tx, bits, state->lsb);
    slot->transaction = (spi_slave_transaction_t){
        .length = capacity * 8,
        .tx_buffer = state->miso >= 0 ? slot->tx : NULL,
        .rx_buffer = state->mosi >= 0 ? slot->rx : NULL,
        .user = state,
    };
    if (check(out, spi_slave_queue_trans(hardware, &slot->transaction, 0))) {
        slot->used = true;
        state->pending++;
        cJSON_AddBoolToObject(out, "queued", true);
        spi_slave_status(state, out);
    }
}

static void spi_slave_read(spi_state_t *state, spi_host_device_t hardware,
                           const cJSON *req, cJSON *out)
{
    int timeout = milliseconds(req, 0);
    if (!require_range(out, "timeout", timeout, 0, 1000)) {
        return;
    }
    spi_slave_transaction_t *transaction = NULL;
    esp_err_t result = state->pending ?
        spi_slave_get_trans_result(hardware, &transaction, milliseconds_to_ticks(timeout)) : ESP_ERR_TIMEOUT;
    if (result == ESP_ERR_TIMEOUT) {
        cJSON_AddBoolToObject(out, "ready", false);
        cJSON_AddStringToObject(out, "data", "");
        cJSON_AddNumberToObject(out, "bits", 0);
        spi_slave_status(state, out);
        return;
    }
    if (check(out, result)) {
        spi_slot_t *slot = (spi_slot_t *)transaction;
        size_t observed = transaction->trans_len;
        size_t read = observed < slot->bits ? observed : slot->bits;
        slot->used = false;
        state->pending--;
        spi_mask_tail(slot->rx, read, state->lsb);
        add_hex(out, "data", slot->rx, state->mosi >= 0 ? (read + 7) / 8 : 0);
        cJSON_AddNumberToObject(out, "bits", observed);
        cJSON_AddNumberToObject(out, "expected_bits", slot->bits);
        cJSON_AddBoolToObject(out, "overflow", observed > slot->bits);
        cJSON_AddBoolToObject(out, "ready", true);
        spi_slave_status(state, out);
    }
}

static void spi_link(int index, const cJSON *req, cJSON *out)
{
    int peer_host = field(req, "peer", index == 0 ? 3 : 2);
    if (!require_range(out, "peer", peer_host, 2, 3)) {
        return;
    }
    int peer_index = peer_host - 2;
    spi_state_t *master = &spi[index];
    spi_state_t *slave = &spi[peer_index];
    const spi_target_t *target = &master->devices[0];
    if (index == peer_index || !target->handle || !slave->slave || target->half_duplex ||
        target->cs_high || master->mosi < 0 || target->cs < 0 || slave->miso < 0 || slave->pending) {
        fail(out, "INVALID_STATE", "link requires a full-duplex SPI master with CS and a separate idle SPI slave with MISO");
        return;
    }
    spi_input(master->mosi, spi_inputs[peer_index].mosi);
    spi_input(master->sclk, spi_inputs[peer_index].sclk);
    spi_input(target->cs, spi_inputs[peer_index].cs);
    spi_input(slave->miso, spi_inputs[index].miso);
    master->peer = peer_host;
    slave->peer = index + 2;
    cJSON_AddNumberToObject(out, "peer", peer_host);
}

static void spi_status(int host, spi_state_t *state, cJSON *out)
{
    cJSON_AddStringToObject(out, "role", state->slave ? "slave" : (state->master_bus ? "master" : "idle"));
    cJSON_AddNumberToObject(out, "max_hardware_bytes", SPI_HW_MAX_BYTES);
    if (!state->slave && !state->master_bus) {
        return;
    }
    cJSON_AddNumberToObject(out, "data_lines", state->data_lines);
    cJSON_AddNumberToObject(out, "max_bytes", state->max_bytes);
    cJSON_AddNumberToObject(out, "mosi", state->mosi);
    cJSON_AddNumberToObject(out, "miso", state->miso);
    cJSON_AddNumberToObject(out, "sclk", state->sclk);
    cJSON_AddNumberToObject(out, "peer", state->peer);
    if (state->slave) {
        cJSON_AddNumberToObject(out, "cs", state->cs);
        cJSON_AddNumberToObject(out, "mode", state->mode);
        cJSON_AddBoolToObject(out, "lsb", state->lsb);
        spi_slave_status(state, out);
        return;
    }
    cJSON_AddBoolToObject(out, "loopback", state->loopback);
    cJSON *devices = cJSON_AddArrayToObject(out, "devices");
    for (int id = 0; id < spi_cs_count(host); id++) {
        const spi_target_t *target = &state->devices[id];
        if (target->handle) {
            cJSON *item = cJSON_CreateObject();
            cJSON_AddItemToArray(devices, item);
            cJSON_AddNumberToObject(item, "device", id);
            spi_target_info(item, target);
        }
    }
}

esp_err_t buses_release(const char *owner)
{
    esp_err_t result = ESP_ERR_NOT_FOUND;
    for (int port = 0; port < I2C_PORT_COUNT; port++) {
        if (strcmp(owner, i2c_owners[port]) == 0) {
            result = i2c_delete(&i2c[port]);
            break;
        }
    }
    if (strcmp(owner, "spi:2") == 0) {
        result = spi_delete(2);
    } else if (strcmp(owner, "spi:3") == 0) {
        result = spi_delete(3);
    } else if (strncmp(owner, "spi:", 4) == 0) {
        for (int host = 2; host <= 3 && result == ESP_ERR_NOT_FOUND; host++) {
            for (int device = 1; device < spi_cs_count(host); device++) {
                char individual[16];
                spi_device_owner(individual, host, device);
                if (strcmp(owner, individual) == 0) {
                    result = spi_remove_target(&spi[host - 2].devices[device]);
                    break;
                }
            }
        }
    }
    if (result == ESP_OK) {
        unclaim(owner);
    }
    return result;
}

static bool dispatch_i2c(const char *cmd, const cJSON *req, cJSON *out)
{
    bool config = strcmp(cmd, "config") == 0;
    bool scan = strcmp(cmd, "scan") == 0;
    bool transfer = strcmp(cmd, "transfer") == 0;
    bool sequence = strcmp(cmd, "sequence") == 0;
    bool reset = strcmp(cmd, "reset") == 0;
    bool write = strcmp(cmd, "slave_write") == 0;
    bool read = strcmp(cmd, "slave_read") == 0;
    bool status = strcmp(cmd, "status") == 0;
    if (!(config || scan || transfer || sequence || reset || write || read || status)) {
        return false;
    }
    int port = field(req, "port", -1);
    if (!require_range(out, "port", port, 0, I2C_PORT_COUNT - 1)) {
        return true;
    }
    i2c_state_t *state = &i2c[port];
    if (config) {
        i2c_configure(port, i2c_owners[port], req, out);
    } else if (status) {
        i2c_status(state, port, out);
    } else if ((write || read) ? !state->slave : !state->master) {
        fail(out, "INVALID_STATE", (write || read) ? "configure this I2C port as a slave" :
             "configure this I2C port as a master");
    } else if (scan) {
        i2c_scan(state, req, out);
    } else if (transfer) {
        i2c_transfer(state, req, out);
    } else if (sequence) {
        i2c_sequence(state, req, out);
    } else if (reset) {
        check(out, i2c_master_bus_reset(state->master));
    } else if (write) {
        i2c_slave_send(state, req, out);
    } else {
        i2c_slave_read(state, req, out);
    }
    return true;
}

static bool dispatch_spi(const char *cmd, const cJSON *req, cJSON *out)
{
    bool config = strcmp(cmd, "config") == 0;
    bool device_config = strcmp(cmd, "device_config") == 0;
    bool transfer = strcmp(cmd, "transfer") == 0;
    bool queue = strcmp(cmd, "slave_queue") == 0;
    bool read = strcmp(cmd, "slave_read") == 0;
    bool slave_status = strcmp(cmd, "slave_status") == 0;
    bool status = strcmp(cmd, "status") == 0;
    bool link = strcmp(cmd, "link") == 0;
    bool unlink = strcmp(cmd, "unlink") == 0;
    if (!(config || device_config || transfer || queue || read || status || slave_status || link || unlink)) {
        return false;
    }
    int host = field(req, "host", -1);
    if (!require_range(out, "host", host, 2, 3)) {
        return true;
    }
    spi_state_t *state = &spi[host - 2];
    spi_host_device_t hardware = host == 2 ? SPI2_HOST : SPI3_HOST;
    if (config) {
        spi_configure(host, host == 2 ? "spi:2" : "spi:3", req, out);
    } else if (status) {
        spi_status(host, state, out);
    } else if ((queue || read || slave_status) ? !state->slave : !state->devices[0].handle) {
        fail(out, "INVALID_STATE", (queue || read || slave_status) ? "configure this SPI host as a slave" :
             "configure this SPI host as a master");
    } else if (device_config) {
        spi_configure_device(host, hardware, state, req, out);
    } else if (transfer) {
        spi_transfer(host, state, req, out);
    } else if (queue) {
        spi_slave_queue(state, hardware, req, out);
    } else if (read) {
        spi_slave_read(state, hardware, req, out);
    } else if (slave_status) {
        spi_slave_status(state, out);
    } else if (link) {
        spi_link(host - 2, req, out);
    } else {
        spi_unlink(host - 2);
    }
    return true;
}

bool buses_command(const char *cmd, const cJSON *req, cJSON *out)
{
    if (strncmp(cmd, "i2c.", 4) == 0) {
        return dispatch_i2c(cmd + 4, req, out);
    }
    if (strncmp(cmd, "spi.", 4) == 0) {
        return dispatch_spi(cmd + 4, req, out);
    }
    return false;
}

void buses_caps(cJSON *out)
{
    cJSON *i2c_ports = cJSON_AddArrayToObject(out, "i2c_ports");
    cJSON *i2c_slave_ports = cJSON_AddArrayToObject(out, "i2c_slave_ports");
    for (int port = 0; port < I2C_PORT_COUNT; port++) {
        cJSON_AddItemToArray(i2c_ports, cJSON_CreateNumber(port));
        if (port != LP_I2C_NUM_0) {
            cJSON_AddItemToArray(i2c_slave_ports, cJSON_CreateNumber(port));
        }
    }
    cJSON_AddNumberToObject(out, "i2c_max_bytes", BUS_BYTES);
    cJSON_AddNumberToObject(out, "i2c_max_jobs", MAX_I2C_JOBS);
    cJSON_AddNumberToObject(out, "i2c_max_frames", I2C_RX_FRAMES);

    cJSON *hosts = cJSON_AddArrayToObject(out, "spi_hosts");
    cJSON *lines_by_host = cJSON_AddObjectToObject(out, "spi_lines");
    cJSON *cs_by_host = cJSON_AddObjectToObject(out, "spi_max_cs");
    for (int host = 2; host <= 3; host++) {
        cJSON_AddItemToArray(hosts, cJSON_CreateNumber(host));
        const char *key = host == 2 ? "2" : "3";
        cJSON *lines = cJSON_AddArrayToObject(lines_by_host, key);
        for (int width = 1; width <= (host == 2 ? 8 : 4); width *= 2) {
            cJSON_AddItemToArray(lines, cJSON_CreateNumber(width));
        }
        cJSON_AddNumberToObject(cs_by_host, key, spi_cs_count(host));
    }
    cJSON_AddNumberToObject(out, "spi_max_bytes", SPI_MAX_BYTES);
    cJSON_AddNumberToObject(out, "spi_default_max_bytes", SPI_DEFAULT_BYTES);
    cJSON_AddNumberToObject(out, "spi_max_queue", SPI_MAX_QUEUE);
}
