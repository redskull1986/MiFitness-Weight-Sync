"""Constants for the Mi Fitness Weight Sync integration."""
DOMAIN = "mi_fitness_sync"

CONF_REGION = "region"
CONF_WEIGHT_ENTITY = "weight_entity"
CONF_EXTRA_ENTITIES = "extra_entities"

# Optional body-composition metrics mapped to Mi cloud value-JSON keys
EXTRA_METRICS = {
    "fat": "body_fat_rate",
    "muscle": "muscle_rate",
    "water": "water_rate",
    "protein": "protein_rate",
    "visceral_fat": "visceral_fat",
    "bone": "bone_mass",
}

# wait this many seconds after a new weight before uploading (debounce)
UPLOAD_DELAY_SECONDS = 10

# metrics whose Mi value is a percentage (Mi derives kg from weight itself);
# mass-unit sensors for these are converted to % before upload
RATE_METRICS = {"fat", "muscle", "water", "protein"}

# Xiaomi passport / health endpoints
SID = "miothealth"
STS_CALLBACK = "https://sts-hlth.io.mi.com/healthapp/sts"
ACCOUNT_HOST = "https://account.xiaomi.com"
USER_AGENT = (
    "APP/com.xiaomi.miwatch.pro APPV/3.49.1 "
    "iosPassportSDK/4.2.64 iOS/18.7.8 MK/aVBob25lMTQsMw== "
    "DEVT/aVBob25l DEVS/aU9T BRA/QXBwbGU= L/en_US miHSTS"
)
AUTH_KEY = "rwelJuWBFJxmbMKD"
UPLOAD_SID = "xiaomiwear_app_manually"

REGIONS = ["cn", "sg", "us", "de", "ru", "i2"]
