#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "cJSON.h"
#include "esp_err.h"

int field(const cJSON *req, const char *key, int fallback);
bool flag(const cJSON *req, const char *key, bool fallback);
const char *string(const cJSON *req, const char *key, const char *fallback);
void fail(cJSON *out, const char *code, const char *message);
bool check(cJSON *out, esp_err_t error);
bool claim(cJSON *out, const char *owner, const int *pins, size_t count);
void unclaim(const char *owner);
int read_hex(const cJSON *req, const char *key, uint8_t *data, size_t capacity);
void add_hex(cJSON *out, const char *key, const uint8_t *data, size_t len);

bool signals_command(const char *cmd, const cJSON *req, cJSON *out);
esp_err_t signals_release(const char *owner);
void signals_caps(cJSON *out);
bool buses_command(const char *cmd, const cJSON *req, cJSON *out);
esp_err_t buses_release(const char *owner);
void buses_caps(cJSON *out);
bool audio_command(const char *cmd, const cJSON *req, cJSON *out);
esp_err_t audio_release(const char *owner);
void audio_caps(cJSON *out);
void audio_state(cJSON *resources);
