"""Constants for the Mi Fitness Weight Sync integration."""
DOMAIN = "mi_fitness_sync"

CONF_REGION = "region"
CONF_WEIGHT_ENTITY = "weight_entity"
CONF_EXTRA_ENTITIES = "extra_entities"
CONF_WEIGHT_UNIT = "weight_unit"
CONF_TRIGGER_ENTITY = "trigger_entity"

# known mass units and their factor to kilograms; used for the weight
# sensor and for absolute (non-%) metric sensors
MASS_UNITS = {
    "kg": 1.0,
    "g": 0.001,
    "lb": 0.45359237,
    "lbs": 0.45359237,
    "st": 6.35029318,
    "oz": 0.028349523125,
}


def to_kg(value: float, unit: str | None) -> float:
    """Convert a mass value to kg; unknown/missing units are assumed kg."""
    factor = MASS_UNITS.get((unit or "kg").strip().lower(), 1.0)
    return value * factor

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

# plausible value ranges per metric (final, converted values);
# readings outside the range are not uploaded
METRIC_BOUNDS = {
    "fat": (0.0, 100.0),
    "muscle": (0.0, 100.0),
    "water": (0.0, 100.0),
    "protein": (0.0, 100.0),
    "visceral_fat": (0.0, 30.0),
    "bone": (0.0, 10.0),
}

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

# region server codes with human-readable labels (order = UI order);
# REGIONS is derived so both lists can never drift apart
REGION_LABELS = [
    ("de", "Europe (de)"),
    ("sg", "Singapore (sg)"),
    ("us", "United States (us)"),
    ("cn", "China (cn)"),
    ("ru", "Russia (ru)"),
    ("i2", "India (i2)"),
]
REGIONS = [r for r, _ in REGION_LABELS]
