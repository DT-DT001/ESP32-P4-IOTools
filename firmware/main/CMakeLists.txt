idf_component_register(
    SRCS "control.c" "signals.c" "buses.c" "audio.c"
    INCLUDE_DIRS "."
    PRIV_REQUIRES cjson esp_adc esp_driver_gpio esp_driver_i2c esp_driver_i2s esp_driver_ledc
        esp_app_format esp_driver_mcpwm esp_driver_pcnt esp_driver_spi esp_driver_uart
        esp_hw_support esp_timer
)
