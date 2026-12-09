#include "control.h"

#include <stdlib.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/i2s_pdm.h"
#include "driver/i2s_std.h"
#include "driver/i2s_tdm.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "sdkconfig.h"

enum {
    AUDIO_PORTS = 3,
    AUDIO_BYTES = 2048,
    AUDIO_TIMEOUT_MS = 500,
    SAMPLE_RATE_MIN = 1000,
    SAMPLE_RATE_MAX = 384000,
    PDM_RAW_RATE_MIN = 512000,
    PDM_RAW_RATE_MAX = 5000000,
    PDM_PCM_RATE_MIN = 8000,
    PDM_PCM_RATE_MAX = 96000,
    AUDIO_DMA_DESCRIPTORS = 6,
    AUDIO_DMA_TARGET_BYTES = 512,
    AUDIO_DMA_MAX_BYTES = 4096 - CONFIG_CACHE_L1_CACHE_LINE_SIZE,
};

typedef enum { AUDIO_STD, AUDIO_TDM, AUDIO_PDM_RAW, AUDIO_PDM_PCM } audio_mode_t;
typedef enum { AUDIO_TX, AUDIO_RX, AUDIO_DUPLEX } audio_direction_t;
typedef enum { AUDIO_PHILIPS, AUDIO_MSB, AUDIO_PCM_SHORT, AUDIO_PCM_LONG } audio_format_t;
typedef enum { AUDIO_MASTER, AUDIO_SLAVE } audio_role_t;

static const char *const owners[AUDIO_PORTS] = {"i2s:0", "i2s:1", "i2s:2"};
static const char *const modes[] = {"std", "tdm", "pdm_raw", "pdm_pcm", NULL};
static const char *const directions[] = {"tx", "rx", "duplex", NULL};
static const char *const formats[] = {"philips", "msb", "pcm_short", "pcm_long", NULL};
static const char *const roles[] = {"master", "slave", NULL};
static const char *const sample_slots[] = {"", "left", "right", "both", NULL};
static const char *const clock_sources[] = {"default", "xtal", "apll", NULL};
static const i2s_clock_src_t clocks[] = {I2S_CLK_SRC_DEFAULT, I2S_CLK_SRC_XTAL, I2S_CLK_SRC_APLL};
static const int mclk_multiples[] = {0, 128, 192, 256, 384, 512, 576, 768, 1024, 1152};

typedef struct {
    audio_mode_t mode;
    audio_role_t role;
    audio_direction_t direction;
    audio_format_t format;
    int rate, bits, slot_bits, channels, slot, slots, slot_mask;
    int bclk, ws, mclk, dout, din;
    int clock_source, mclk_multiple, actual_multiple, frame_bytes;
    bool invert_bclk, invert_ws, invert_mclk, loopback;
} audio_config_t;

typedef struct {
    audio_config_t config;
    i2s_chan_handle_t tx, rx;
    bool tx_running, rx_running, configured;
    uint64_t tx_bytes, rx_bytes;
} audio_state_t;

static audio_state_t audio[AUDIO_PORTS];

static int pick(const cJSON *req, const char *key, const char *fallback, const char *const values[])
{
    const char *value = string(req, key, fallback);
    for (int i = 0; values[i]; ++i) {
        if (strcmp(values[i], value) == 0) {
            return i;
        }
    }
    return -1;
}

static bool invalid(cJSON *out, const char *message)
{
    fail(out, "INVALID_ARGUMENT", message);
    return false;
}

static bool pdm_mode(audio_mode_t mode)
{
    return mode == AUDIO_PDM_RAW || mode == AUDIO_PDM_PCM;
}

static bool valid_width(int bits)
{
    return bits == 8 || bits == 16 || bits == 24 || bits == 32;
}

static bool select_mclk(audio_config_t *cfg, cJSON *out)
{
    bool allowed = false;
    for (size_t i = 0; i < sizeof(mclk_multiples) / sizeof(mclk_multiples[0]); ++i) {
        allowed |= cfg->mclk_multiple == mclk_multiples[i];
    }
    if (!allowed) {
        return invalid(out, "Invalid MCLK multiple. Use 0 for automatic selection.");
    }
    const int slot_bits = cfg->slot_bits ? cfg->slot_bits : cfg->bits;
    const int frame_bits = slot_bits * cfg->slots;
    const int preferred = slot_bits == 24 ? 384 : 256;
    cfg->actual_multiple = cfg->mclk_multiple;
    if (cfg->actual_multiple == 0) {
        const int source_hz = cfg->clock_source == 1 || CONFIG_ESP32P4_REV_MIN_FULL < 300 ? 40000000 : 160000000;
        const int min_for_rate = source_hz / (256 * cfg->rate) + 1;
        const int min_ratio = cfg->direction == AUDIO_DUPLEX ? 4 : (cfg->mode == AUDIO_TDM ? 3 : 2);
        int target = preferred > min_for_rate ? preferred : min_for_rate;
        if (target < min_ratio * frame_bits) {
            target = min_ratio * frame_bits;
        }
        cfg->actual_multiple = ((target + frame_bits - 1) / frame_bits) * frame_bits;
        if (cfg->clock_source != 2 && (int64_t)cfg->actual_multiple * cfg->rate * 2 >= source_hz) {
            // High sample rates can use a smaller exact divider than the usual 256/384 Fs.
            const int min_divider = (min_for_rate + frame_bits - 1) / frame_bits;
            cfg->actual_multiple = (min_divider > min_ratio ? min_divider : min_ratio) * frame_bits;
        }
    }
    if (slot_bits == 24 && cfg->actual_multiple % 3 != 0) {
        return invalid(out, "A 24-bit slot requires a MCLK multiple divisible by 3.");
    }
    if (cfg->role == AUDIO_MASTER) {
        if (cfg->actual_multiple % frame_bits != 0 || cfg->actual_multiple < frame_bits) {
            return invalid(out, "MCLK must be an integer multiple of BCLK for the selected frame.");
        }
        if ((cfg->direction == AUDIO_DUPLEX && cfg->actual_multiple / frame_bits < 4) ||
                (cfg->mode == AUDIO_TDM && cfg->actual_multiple / frame_bits < 3)) {
            return invalid(out, "Increase the MCLK multiplier for the selected I2S frame.");
        }
    }
    return true;
}

static bool parse_audio_config(int port, const cJSON *req, cJSON *out, audio_config_t *cfg)
{
    const int mode = pick(req, "mode", "std", modes);
    const int direction = pick(req, "direction", "duplex", directions);
    const int role = pick(req, "role", "master", roles);
    const int format = pick(req, "format", "philips", formats);
    const int clock_source = pick(req, "clock_source", "default", clock_sources);
    if (mode < 0 || direction < 0 || role < 0 || format < 0 || clock_source < 0) {
        return invalid(out, "Unknown I2S mode, role, direction, format, or clock source.");
    }
    const bool pdm = pdm_mode(mode);
    *cfg = (audio_config_t){
        .mode = mode, .direction = direction, .role = role, .format = format,
        .rate = field(req, "rate", mode == AUDIO_PDM_RAW ? 1536000 : (pdm ? 24000 : 48000)),
        .bits = field(req, "bits", 16), .slot_bits = field(req, "slot_bits", 0),
        .channels = field(req, "channels", pdm ? 1 : 2),
        .slots = mode == AUDIO_TDM ? field(req, "slots", 4) : 2,
        .mclk_multiple = field(req, "mclk_multiple", 0), .clock_source = clock_source,
        .bclk = field(req, "bclk", -1), .ws = field(req, "ws", -1), .mclk = field(req, "mclk", -1),
        .dout = field(req, "dout", -1), .invert_bclk = flag(req, "invert_bclk", false),
        .invert_ws = flag(req, "invert_ws", false), .invert_mclk = flag(req, "invert_mclk", false),
        .loopback = flag(req, "loopback", false),
    };
    cfg->din = field(req, "din", cfg->loopback ? cfg->dout : -1);
    if (!valid_width(cfg->bits) || (cfg->slot_bits != 0 && !valid_width(cfg->slot_bits)) ||
            (cfg->slot_bits != 0 && cfg->slot_bits < cfg->bits)) {
        return invalid(out, "I2S bit width must be 8, 16, 24 or 32, and the slot must fit the sample.");
    }
    if ((direction != AUDIO_RX) != (cfg->dout >= 0) || (direction != AUDIO_TX) != (cfg->din >= 0) ||
            cfg->dout < -1 || cfg->din < -1 || cfg->bclk < 0 || cfg->mclk < -1) {
        return invalid(out, "Select BCLK and the data GPIOs required by the I2S direction.");
    }
    if (pdm) {
        if (direction == AUDIO_DUPLEX || cfg->ws != -1 || cfg->mclk != -1 || cfg->loopback ||
                cfg->bits != 16 || (cfg->slot_bits != 0 && cfg->slot_bits != 16) || cfg->mclk_multiple != 0 ||
                cfg->invert_ws || cfg->invert_mclk) {
            return invalid(out, "PDM uses 16-bit data and a single direction with BCLK and one data GPIO.");
        }
        if (mode == AUDIO_PDM_PCM && port != I2S_NUM_0) {
            return invalid(out, "Hardware PDM/PCM conversion is supported on I2S 0.");
        }
        const int min_rate = mode == AUDIO_PDM_RAW ? PDM_RAW_RATE_MIN : PDM_PCM_RATE_MIN;
        const int max_rate = mode == AUDIO_PDM_RAW ? PDM_RAW_RATE_MAX : PDM_PCM_RATE_MAX;
        if (cfg->rate < min_rate || cfg->rate > max_rate) {
            return invalid(out, "PDM rate is outside the supported range for this mode.");
        }
    } else {
        if (cfg->rate < SAMPLE_RATE_MIN || cfg->rate > SAMPLE_RATE_MAX || cfg->ws < 0) {
            return invalid(out, "Select WS and a sample rate from 1000 to 384000 Hz.");
        }
        if (mode == AUDIO_STD && format == AUDIO_PCM_LONG) {
            return invalid(out, "Use TDM mode for PCM Long format.");
        }
        if (cfg->loopback && (direction != AUDIO_DUPLEX || cfg->din != cfg->dout)) {
            return invalid(out, "Pin loopback requires duplex and the same GPIO for DIN and DOUT.");
        }
    }
    if (mode == AUDIO_TDM) {
        if (cfg->slots < (format == AUDIO_PCM_SHORT ? 1 : 2) || cfg->slots > 16) {
            return invalid(out, "Choose 2–16 TDM slots (1–16 in PCM Short mode).");
        }
        const int all = (1 << cfg->slots) - 1;
        cfg->slot_mask = field(req, "slot_mask", all);
        if (cfg->slot_mask < 1 || cfg->slot_mask > all) {
            return invalid(out, "TDM slot mask must enable at least one of the selected slots.");
        }
        cfg->channels = __builtin_popcount((unsigned)cfg->slot_mask);
        cfg->slot = I2S_STD_SLOT_BOTH;
    } else {
        cfg->slot = pick(req, "slot", cfg->channels == 1 ? "left" : "both", sample_slots);
        if ((cfg->channels != 1 && cfg->channels != 2) || cfg->slot <= 0 ||
                (cfg->channels == 2 && cfg->slot != I2S_STD_SLOT_BOTH) ||
                (pdm && direction == AUDIO_RX && cfg->channels == 1 && cfg->slot == I2S_STD_SLOT_BOTH)) {
            return invalid(out, "Choose one valid mono slot or both stereo slots.");
        }
        cfg->slot_mask = cfg->slot;
    }
    cfg->frame_bytes = cfg->channels * cfg->bits / 8;
    return pdm || select_mclk(cfg, out);
}

static i2s_slot_mode_t slot_mode(const audio_config_t *cfg)
{
    return cfg->channels == 1 ? I2S_SLOT_MODE_MONO : I2S_SLOT_MODE_STEREO;
}

static esp_err_t init_std(i2s_chan_handle_t handle, const audio_config_t *cfg, bool rx)
{
    i2s_std_config_t driver = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(cfg->rate),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(cfg->bits, slot_mode(cfg)),
        .gpio_cfg = {
            .mclk = cfg->mclk, .bclk = cfg->bclk, .ws = cfg->ws, .dout = cfg->dout, .din = cfg->din,
            .invert_flags = {.mclk_inv = cfg->invert_mclk, .bclk_inv = cfg->invert_bclk, .ws_inv = cfg->invert_ws},
        },
    };
    driver.clk_cfg.clk_src = clocks[cfg->clock_source];
    driver.clk_cfg.mclk_multiple = cfg->actual_multiple;
    driver.slot_cfg.slot_bit_width = cfg->slot_bits;
    bool pcm = cfg->format == AUDIO_PCM_SHORT;
    driver.slot_cfg.ws_width = pcm ? 1 : (cfg->slot_bits ? cfg->slot_bits : cfg->bits);
    driver.slot_cfg.ws_pol = pcm;
    driver.slot_cfg.bit_shift = cfg->format != AUDIO_MSB;
    driver.slot_cfg.slot_mask = rx && cfg->channels == 1 && cfg->slot == I2S_STD_SLOT_BOTH ?
                                I2S_STD_SLOT_LEFT : cfg->slot;
    return i2s_channel_init_std_mode(handle, &driver);
}

static esp_err_t init_tdm(i2s_chan_handle_t handle, const audio_config_t *cfg)
{
    i2s_tdm_config_t driver = {
        .clk_cfg = I2S_TDM_CLK_DEFAULT_CONFIG(cfg->rate),
        .slot_cfg = I2S_TDM_PHILIPS_SLOT_DEFAULT_CONFIG(cfg->bits, I2S_SLOT_MODE_STEREO, cfg->slot_mask),
        .gpio_cfg = {
            .mclk = cfg->mclk, .bclk = cfg->bclk, .ws = cfg->ws, .dout = cfg->dout, .din = cfg->din,
            .invert_flags = {.mclk_inv = cfg->invert_mclk, .bclk_inv = cfg->invert_bclk, .ws_inv = cfg->invert_ws},
        },
    };
    driver.clk_cfg.clk_src = clocks[cfg->clock_source];
    driver.clk_cfg.mclk_multiple = cfg->actual_multiple;
    driver.slot_cfg.slot_bit_width = cfg->slot_bits;
    driver.slot_cfg.total_slot = cfg->slots;
    driver.slot_cfg.skip_mask = true;  // DMA contains enabled slots only.
    driver.slot_cfg.bit_shift = cfg->format != AUDIO_MSB;
    if (cfg->format == AUDIO_PCM_SHORT || cfg->format == AUDIO_PCM_LONG) {
        driver.slot_cfg.ws_width = cfg->format == AUDIO_PCM_SHORT ? 1 : (cfg->slot_bits ? cfg->slot_bits : cfg->bits);
        driver.slot_cfg.ws_pol = true;
    }
    return i2s_channel_init_tdm_mode(handle, &driver);
}

static esp_err_t init_pdm_tx(i2s_chan_handle_t handle, const audio_config_t *cfg)
{
    i2s_pdm_tx_config_t driver = {
        .clk_cfg = I2S_PDM_TX_CLK_DEFAULT_CONFIG(cfg->rate),
        .slot_cfg = I2S_PDM_TX_SLOT_PCM_FMT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, slot_mode(cfg)),
        .gpio_cfg = {.clk = cfg->bclk, .dout = cfg->dout, .dout2 = I2S_GPIO_UNUSED,
                     .invert_flags = {.clk_inv = cfg->invert_bclk}},
    };
    driver.clk_cfg.clk_src = clocks[cfg->clock_source];
    if (cfg->mode == AUDIO_PDM_RAW) {
        driver.slot_cfg.data_fmt = I2S_PDM_DATA_FMT_RAW;
        driver.slot_cfg.hp_en = false;
    }
    return i2s_channel_init_pdm_tx_mode(handle, &driver);
}

static esp_err_t init_pdm_rx(i2s_chan_handle_t handle, const audio_config_t *cfg)
{
    i2s_pdm_rx_config_t driver = {
        .clk_cfg = I2S_PDM_RX_CLK_DEFAULT_CONFIG(cfg->rate),
        .slot_cfg = I2S_PDM_RX_SLOT_PCM_FMT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, slot_mode(cfg)),
        .gpio_cfg = {.clk = cfg->bclk, .dins = {cfg->din, I2S_GPIO_UNUSED, I2S_GPIO_UNUSED, I2S_GPIO_UNUSED},
                     .invert_flags = {.clk_inv = cfg->invert_bclk}},
    };
    driver.clk_cfg.clk_src = clocks[cfg->clock_source];
    driver.slot_cfg.slot_mask = cfg->slot;
    if (cfg->mode == AUDIO_PDM_RAW) {
        driver.slot_cfg.data_fmt = I2S_PDM_DATA_FMT_RAW;
        driver.slot_cfg.hp_en = false;
    }
    return i2s_channel_init_pdm_rx_mode(handle, &driver);
}

static esp_err_t init_channel(i2s_chan_handle_t handle, const audio_config_t *cfg, bool rx)
{
    if (!handle) {
        return ESP_OK;
    }
    switch (cfg->mode) {
        case AUDIO_STD: return init_std(handle, cfg, rx);
        case AUDIO_TDM: return init_tdm(handle, cfg);
        default: return rx ? init_pdm_rx(handle, cfg) : init_pdm_tx(handle, cfg);
    }
}

static esp_err_t set_channel_running(i2s_chan_handle_t handle, bool *running, bool next)
{
    if (!handle || *running == next) {
        return ESP_OK;
    }
    esp_err_t result = next ? i2s_channel_enable(handle) : i2s_channel_disable(handle);
    if (result == ESP_OK) {
        *running = next;
    }
    return result;
}

static esp_err_t start_audio(audio_state_t *state)
{
    const bool rx_was_running = state->rx_running;
    esp_err_t result = set_channel_running(state->rx, &state->rx_running, true);
    if (result == ESP_OK) {
        result = set_channel_running(state->tx, &state->tx_running, true);
        if (result != ESP_OK && !rx_was_running) {
            set_channel_running(state->rx, &state->rx_running, false);
        }
    }
    return result;
}

static esp_err_t stop_audio(audio_state_t *state)
{
    const esp_err_t tx = set_channel_running(state->tx, &state->tx_running, false);
    const esp_err_t rx = set_channel_running(state->rx, &state->rx_running, false);
    return tx == ESP_OK ? rx : tx;
}

static esp_err_t delete_channel(i2s_chan_handle_t *channel)
{
    if (!*channel) {
        return ESP_OK;
    }
    esp_err_t result = i2s_del_channel(*channel);
    if (result == ESP_OK) {
        *channel = NULL;
    }
    return result;
}

static esp_err_t delete_audio(int port)
{
    audio_state_t *state = &audio[port];
    esp_err_t result = stop_audio(state);
    if (result != ESP_OK) {
        return result;
    }
    const esp_err_t rx = delete_channel(&state->rx);
    const esp_err_t tx = delete_channel(&state->tx);
    if (rx == ESP_OK && tx == ESP_OK) {
        unclaim(owners[port]);
        *state = (audio_state_t){0};
    }
    return rx == ESP_OK ? tx : rx;
}

static void add_status(int port, cJSON *out)
{
    const audio_state_t *state = &audio[port];
    const audio_config_t *cfg = &state->config;
    cJSON_AddNumberToObject(out, "port", port);
    cJSON_AddBoolToObject(out, "configured", state->configured);
    cJSON_AddBoolToObject(out, "running", state->tx_running || state->rx_running);
    if (!state->configured) {
        return;
    }
    cJSON_AddStringToObject(out, "mode", modes[cfg->mode]);
    cJSON_AddStringToObject(out, "role", roles[cfg->role]);
    cJSON_AddStringToObject(out, "direction", directions[cfg->direction]);
    cJSON_AddStringToObject(out, "format", formats[cfg->format]);
    cJSON_AddStringToObject(out, "slot", sample_slots[cfg->slot]);
    cJSON_AddStringToObject(out, "clock_source", clock_sources[cfg->clock_source]);
    cJSON_AddNumberToObject(out, "rate", cfg->rate);
    cJSON_AddNumberToObject(out, "bits", cfg->bits);
    cJSON_AddNumberToObject(out, "slot_bits", cfg->slot_bits);
    cJSON_AddNumberToObject(out, "channels", cfg->channels);
    cJSON_AddNumberToObject(out, "slots", cfg->slots);
    cJSON_AddNumberToObject(out, "slot_mask", cfg->slot_mask);
    cJSON_AddNumberToObject(out, "bclk", cfg->bclk);
    cJSON_AddNumberToObject(out, "ws", cfg->ws);
    cJSON_AddNumberToObject(out, "mclk", cfg->mclk);
    cJSON_AddNumberToObject(out, "dout", cfg->dout);
    cJSON_AddNumberToObject(out, "din", cfg->din);
    cJSON_AddNumberToObject(out, "mclk_multiple", cfg->mclk_multiple);
    cJSON_AddNumberToObject(out, "frame_bytes", cfg->frame_bytes);
    cJSON_AddBoolToObject(out, "invert_bclk", cfg->invert_bclk);
    cJSON_AddBoolToObject(out, "invert_ws", cfg->invert_ws);
    cJSON_AddBoolToObject(out, "invert_mclk", cfg->invert_mclk);
    cJSON_AddBoolToObject(out, "loopback", cfg->loopback);
    cJSON_AddNumberToObject(out, "tx_bytes", (double)state->tx_bytes);
    cJSON_AddNumberToObject(out, "rx_bytes", (double)state->rx_bytes);
    i2s_chan_info_t info;
    if (i2s_channel_get_info(state->tx ? state->tx : state->rx, &info) == ESP_OK) {
        cJSON_AddNumberToObject(out, "bclk_hz", info.bclk_hz);
        cJSON_AddNumberToObject(out, "mclk_hz", info.mclk_hz);
    }
}

static unsigned dma_frames(const audio_config_t *cfg)
{
    const unsigned bytes = cfg->frame_bytes;
    unsigned group = cfg->bits == 24 ? 3 : 1;
    const unsigned step = group;
    while ((group * bytes) % CONFIG_CACHE_L1_CACHE_LINE_SIZE != 0) {
        group += step;
    }
    if (group * bytes > AUDIO_DMA_MAX_BYTES) {
        // For wide 24-bit TDM with odd channel counts, a descriptor cannot fit a
        // multiple of both the frame group of three and a cache line. Request the
        // closest smaller group of three and let IDF round it to a whole cache line.
        const unsigned aligned = group / step;
        return aligned - aligned % step;
    }
    unsigned groups = (AUDIO_DMA_TARGET_BYTES + bytes * group - 1) / (bytes * group);
    if (groups * group > 511) {
        groups = 511 / group;
    }
    return groups * group;
}

static void configure_audio(int port, const cJSON *req, cJSON *out)
{
    audio_state_t *state = &audio[port];
    if (state->tx || state->rx) {
        check(out, ESP_ERR_INVALID_STATE);
        return;
    }
    audio_config_t cfg;
    if (!parse_audio_config(port, req, out, &cfg)) {
        return;
    }
    if ((cfg.role == AUDIO_MASTER && (!GPIO_IS_VALID_OUTPUT_GPIO(cfg.bclk) ||
            (cfg.ws >= 0 && !GPIO_IS_VALID_OUTPUT_GPIO(cfg.ws)))) ||
            (cfg.mclk >= 0 && !GPIO_IS_VALID_OUTPUT_GPIO(cfg.mclk)) ||
            (cfg.dout >= 0 && !GPIO_IS_VALID_OUTPUT_GPIO(cfg.dout))) {
        invalid(out, "I2S output signals require output-capable GPIOs.");
        return;
    }
    const int pins[] = {cfg.bclk, cfg.ws, cfg.mclk, cfg.dout, cfg.loopback ? -1 : cfg.din};
    if (!claim(out, owners[port], pins, sizeof(pins) / sizeof(pins[0]))) {
        return;
    }
    state->config = cfg;
    i2s_chan_config_t driver = I2S_CHANNEL_DEFAULT_CONFIG(port, cfg.role == AUDIO_MASTER ? I2S_ROLE_MASTER : I2S_ROLE_SLAVE);
    driver.dma_desc_num = AUDIO_DMA_DESCRIPTORS;
    driver.dma_frame_num = dma_frames(&cfg);
    driver.auto_clear_after_cb = true;
    esp_err_t error = i2s_new_channel(&driver, cfg.direction == AUDIO_RX ? NULL : &state->tx,
                                    cfg.direction == AUDIO_TX ? NULL : &state->rx);
    if (error == ESP_OK) {
        error = init_channel(state->tx, &cfg, false);
    }
    if (error == ESP_OK) {
        // With the TX master initialized first, a paired RX channel samples its shared clocks.
        error = init_channel(state->rx, &cfg, true);
    }
    if (error == ESP_OK) {
        error = start_audio(state);
    }
    if (!check(out, error)) {
        delete_audio(port);
        return;
    }
    state->configured = true;
    add_status(port, out);
}

static esp_err_t transfer_audio(i2s_chan_handle_t channel, bool rx, uint8_t *buffer, size_t length,
                                size_t frame, unsigned timeout, size_t *done)
{
    const int64_t deadline = esp_timer_get_time() + timeout * INT64_C(1000);
    *done = 0;
    while (*done < length) {
        size_t amount = 0;
        const size_t remaining = length - *done;
        esp_err_t result = rx ? i2s_channel_read(channel, buffer + *done, remaining, &amount, 0) :
                                i2s_channel_write(channel, buffer + *done, remaining, &amount, 0);
        *done += amount;
        if (result != ESP_ERR_TIMEOUT || *done == length) {
            return result;
        }
        const int64_t wait_us = deadline - esp_timer_get_time();
        if (wait_us <= 0) {
            return ESP_ERR_TIMEOUT;
        }
        // One whole frame needs at most one descriptor wait, so the deadline applies to the request.
        const uint32_t wait_ms = (uint32_t)((wait_us + 999) / 1000) + portTICK_PERIOD_MS - 1;
        result = rx ? i2s_channel_read(channel, buffer + *done, frame, &amount, wait_ms) :
                      i2s_channel_write(channel, buffer + *done, frame, &amount, wait_ms);
        *done += amount;
        if (result != ESP_OK) {
            return result;
        }
    }
    return ESP_OK;
}

static void exchange_audio(audio_state_t *state, cJSON *out, const uint8_t *payload, size_t length, unsigned timeout)
{
    if (state->config.role != AUDIO_MASTER || !state->config.loopback || !state->tx_running || !state->rx_running) {
        invalid(out, "I2S exchange requires running master duplex with same-pin loopback enabled.");
        return;
    }
    const size_t frame = state->config.frame_bytes;
    const size_t guard = frame * 8;
    const size_t marker = frame * 4;
    const size_t transmit_size = guard + marker + length;
    const size_t capture_size = transmit_size + guard;
    uint8_t *tx = calloc(1, transmit_size);
    uint8_t *rx = malloc(capture_size);
    if (!tx || !rx) {
        check(out, ESP_ERR_NO_MEM);
        free(tx);
        free(rx);
        return;
    }
    for (size_t i = 0; i < marker; ++i) {
        tx[guard + i] = (uint8_t)(0xA5U + 73U * i);
    }
    memcpy(tx + guard + marker, payload, length);
    esp_err_t result = stop_audio(state);
    size_t loaded = 0;
    if (result == ESP_OK) {
        result = i2s_channel_preload_data(state->tx, tx, transmit_size, &loaded);
        const esp_err_t start_result = start_audio(state);
        if (result == ESP_OK) {
            result = start_result;
        }
    }
    size_t written = loaded > guard + marker ? loaded - guard - marker : 0;
    state->tx_bytes += written;
    cJSON_AddNumberToObject(out, "written", written);
    if (result == ESP_OK && loaded != transmit_size) {
        result = ESP_ERR_INVALID_SIZE;
    }
    size_t captured = 0;
    if (result == ESP_OK) {
        result = transfer_audio(state->rx, true, rx, capture_size, frame, timeout, &captured);
    }
    size_t offset = 0;
    bool found = false;
    for (size_t i = 0; i + marker <= captured; i += frame) {
        if (memcmp(tx + guard, rx + i, marker) == 0) {
            offset = i + marker;
            found = true;
            break;
        }
    }
    size_t returned = captured - offset;
    if (returned > length) {
        returned = length;
    }
    state->rx_bytes += returned;
    cJSON_AddNumberToObject(out, "read", returned);
    cJSON_AddBoolToObject(out, "matches", found && returned == length && memcmp(payload, rx + offset, length) == 0);
    cJSON_AddBoolToObject(out, "marker_found", found);
    if (result == ESP_ERR_TIMEOUT && found && returned == length) {
        result = ESP_OK;  // The payload was complete even though the trailing capture was not.
    }
    add_hex(out, "data", rx + offset, returned);
    check(out, result);
    free(rx);
    free(tx);
}

static void command_data(int port, const char *action, const cJSON *req, cJSON *out)
{
    audio_state_t *state = &audio[port];
    const bool read = strcmp(action, "read") == 0;
    const bool exchange = strcmp(action, "exchange") == 0;
    const int timeout = field(req, "timeout", 200);
    if (!(read ? state->rx_running : state->tx_running)) {
        check(out, ESP_ERR_INVALID_STATE);
        return;
    }
    if (timeout < 0 || timeout > AUDIO_TIMEOUT_MS) {
        invalid(out, "I2S timeout must be 0–500 ms.");
        return;
    }
    uint8_t *buffer = malloc(AUDIO_BYTES);
    if (!buffer) {
        check(out, ESP_ERR_NO_MEM);
        return;
    }
    const int size = read ? field(req, "length", 0) : read_hex(req, "data", buffer, AUDIO_BYTES);
    if (size < 1 || size > AUDIO_BYTES || size % state->config.frame_bytes != 0) {
        invalid(out, "I2S data length must be whole frames between 1 and 2048 bytes.");
        free(buffer);
        return;
    }
    if (exchange) {
        exchange_audio(state, out, buffer, size, timeout);
    } else {
        size_t count;
        i2s_chan_handle_t channel = read ? state->rx : state->tx;
        const esp_err_t result = transfer_audio(channel, read, buffer, size, state->config.frame_bytes, timeout, &count);
        if (read) {
            state->rx_bytes += count;
            cJSON_AddNumberToObject(out, "read", count);
            add_hex(out, "data", buffer, count);
        } else {
            state->tx_bytes += count;
            cJSON_AddNumberToObject(out, "written", count);
        }
        check(out, result);
    }
    free(buffer);
}

bool audio_command(const char *cmd, const cJSON *req, cJSON *out)
{
    if (strncmp(cmd, "i2s.", 4) != 0) {
        return false;
    }
    const char *action = cmd + 4;
    const int port = field(req, "port", 0);
    if (port < 0 || port >= AUDIO_PORTS) {
        invalid(out, "I2S port must be 0, 1, or 2.");
        return true;
    }
    audio_state_t *state = &audio[port];
    if (strcmp(action, "config") == 0) {
        configure_audio(port, req, out);
    } else if (strcmp(action, "status") == 0) {
        add_status(port, out);
    } else if (strcmp(action, "start") == 0 || strcmp(action, "stop") == 0) {
        if (state->configured) {
            check(out, strcmp(action, "start") == 0 ? start_audio(state) : stop_audio(state));
            add_status(port, out);
        } else {
            check(out, ESP_ERR_INVALID_STATE);
        }
    } else if (strcmp(action, "read") == 0 || strcmp(action, "write") == 0 || strcmp(action, "exchange") == 0) {
        command_data(port, action, req, out);
    } else {
        return false;
    }
    return true;
}

esp_err_t audio_release(const char *owner)
{
    for (int port = 0; port < AUDIO_PORTS; ++port) {
        if (strcmp(owner, owners[port]) == 0) {
            return audio[port].tx || audio[port].rx ? delete_audio(port) : ESP_ERR_NOT_FOUND;
        }
    }
    return ESP_ERR_NOT_FOUND;
}

void audio_state(cJSON *resources)
{
    for (int port = 0; port < AUDIO_PORTS; ++port) {
        if (!audio[port].configured) {
            continue;
        }
        cJSON *config = cJSON_CreateObject();
        if (config) {
            add_status(port, config);
            cJSON_DeleteItemFromObjectCaseSensitive(resources, owners[port]);
            cJSON_AddItemToObject(resources, owners[port], config);
        }
    }
}

void audio_caps(cJSON *out)
{
    cJSON *ports = cJSON_AddArrayToObject(out, "i2s_ports");
    for (int port = 0; port < AUDIO_PORTS; ++port) {
        cJSON_AddItemToArray(ports, cJSON_CreateNumber(port));
    }
    cJSON *pdm_ports = cJSON_AddArrayToObject(out, "i2s_pdm_pcm_ports");
    cJSON_AddItemToArray(pdm_ports, cJSON_CreateNumber(I2S_NUM_0));
    cJSON *supported_modes = cJSON_AddArrayToObject(out, "i2s_modes");
    for (int i = 0; modes[i]; ++i) {
        cJSON_AddItemToArray(supported_modes, cJSON_CreateString(modes[i]));
    }
    cJSON *supported_clocks = cJSON_AddArrayToObject(out, "i2s_clock_sources");
    for (int i = 0; clock_sources[i]; ++i) {
        cJSON_AddItemToArray(supported_clocks, cJSON_CreateString(clock_sources[i]));
    }
    cJSON_AddItemToObject(out, "i2s_mclk_multiples",
                        cJSON_CreateIntArray(mclk_multiples, sizeof(mclk_multiples) / sizeof(mclk_multiples[0])));
    cJSON_AddNumberToObject(out, "i2s_max_bytes", AUDIO_BYTES);
    cJSON_AddNumberToObject(out, "i2s_max_timeout", AUDIO_TIMEOUT_MS);
    cJSON_AddNumberToObject(out, "i2s_min_rate", SAMPLE_RATE_MIN);
    cJSON_AddNumberToObject(out, "i2s_max_rate", SAMPLE_RATE_MAX);
    cJSON_AddNumberToObject(out, "i2s_pdm_raw_min_rate", PDM_RAW_RATE_MIN);
    cJSON_AddNumberToObject(out, "i2s_pdm_raw_max_rate", PDM_RAW_RATE_MAX);
    cJSON_AddNumberToObject(out, "i2s_pdm_pcm_min_rate", PDM_PCM_RATE_MIN);
    cJSON_AddNumberToObject(out, "i2s_pdm_pcm_max_rate", PDM_PCM_RATE_MAX);
}
