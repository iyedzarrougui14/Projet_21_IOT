#include <Wire.h>
#include <math.h>

#define TRIG_PIN 9
#define ECHO_PIN 10
#define MOTOR_PIN 3      // Verifie que IN du moteur est bien sur D3 (ou mets 5 si sur D5)
#define BUTTON_PIN 2     // Bouton poussoir sur D2 (avec INPUT_PULLUP vers GND)
#define ALERT_LED_PIN 13

// Adresse I2C du MPU-6050
const int MPU_ADDR = 0x68;

// Seuils de detection en centimetres
const int MAX_DISTANCE = 150;
const int MEDIUM_DISTANCE = 100;
const int DANGER_DISTANCE = 50;

// Duree des impulsions de vibration
const unsigned long SLOW_CYCLE = 1000;
const unsigned long MEDIUM_CYCLE = 350;
const unsigned long VIBRATION_ON = 120;

// Seuils de detection de chute (en g, plage +-8g -> 4096 LSB/g)
const float FREEFALL_THRESH = 0.45;
const unsigned long FREEFALL_WINDOW_MS = 600;
const float IMPACT_THRESH = 2.3;

// Timing clic simple / double clic / appui long (en ms)
const unsigned long DEBOUNCE_MS = 40;
const unsigned long DOUBLE_CLICK_WINDOW_MS = 380;
const unsigned long LONG_PRESS_MS = 800;

enum VibrationMode {
  OFF,
  SLOW,
  MEDIUM,
  CONTINUOUS
};

const unsigned long SERIAL_LOG_INTERVAL_MS = 500;
unsigned long lastSerialLog = 0;
VibrationMode lastLoggedMode = OFF;
float lastLoggedDistance = -999.0;

VibrationMode currentMode = OFF;
unsigned long patternStart = 0;

float distance = -1;

bool mpuReady = false;
bool freeFallDetected = false;
unsigned long freeFallTime = 0;

// Etat du bouton
bool stableButtonState = HIGH;
bool lastReading = HIGH;
unsigned long lastDebounceTime = 0;
unsigned long pressStartTime = 0;
bool longPressTriggered = false;
uint8_t clickCount = 0;
unsigned long firstClickReleaseTime = 0;

bool initMPU6050() {
  Wire.beginTransmission(MPU_ADDR);
  Wire.write(0x6B); // PWR_MGMT_1
  Wire.write(0);    // Reveiller le MPU-6050
  if (Wire.endTransmission(true) != 0) {
    return false;
  }

  Wire.beginTransmission(MPU_ADDR);
  Wire.write(0x1C); // ACCEL_CONFIG
  Wire.write(0x10); // +-8g (4096 LSB/g)
  if (Wire.endTransmission(true) != 0) {
    return false;
  }

  return true;
}

void resetButtonState() {
  stableButtonState = digitalRead(BUTTON_PIN);
  lastReading = stableButtonState;
  lastDebounceTime = millis();
  longPressTriggered = false;
  clickCount = 0;
  firstClickReleaseTime = 0;
}

void triggerFallAlert(float impactG, bool isManualSOS) {
  Serial.println();
  Serial.println("========================================");
  if (isManualSOS) {
    Serial.println(">>> MANUAL SOS TRIGGERED BY BUTTON! <<<");
    Serial.println("EVENT:SOS");
  } else {
    Serial.print(">>> FALL DETECTED! Impact: ");
    Serial.print(impactG, 2);
    Serial.println("g <<<");
    Serial.println("EVENT:FALL");
    Serial.println("(Appuyez sur le bouton D2 pour annuler l'alerte)");
  }
  Serial.println("========================================");
  Serial.println();

  delay(250);

  for (int i = 0; i < 10; i++) {
    digitalWrite(ALERT_LED_PIN, HIGH);
    digitalWrite(MOTOR_PIN, HIGH);

    for (int t = 0; t < 15; t++) {
      if (digitalRead(BUTTON_PIN) == LOW) {
        digitalWrite(ALERT_LED_PIN, LOW);
        digitalWrite(MOTOR_PIN, LOW);
        Serial.println(">>> ALERTE ANNULEE PAR L'UTILISATEUR (EVENT:CANCEL) <<<");
        delay(300);
        currentMode = OFF;
        patternStart = millis();
        lastSerialLog = millis();
        resetButtonState();
        return;
      }
      delay(10);
    }

    digitalWrite(ALERT_LED_PIN, LOW);
    digitalWrite(MOTOR_PIN, LOW);

    for (int t = 0; t < 15; t++) {
      if (digitalRead(BUTTON_PIN) == LOW) {
        Serial.println(">>> ALERTE ANNULEE PAR L'UTILISATEUR (EVENT:CANCEL) <<<");
        delay(300);
        currentMode = OFF;
        patternStart = millis();
        lastSerialLog = millis();
        resetButtonState();
        return;
      }
      delay(10);
    }
  }

  currentMode = OFF;
  patternStart = millis();
  lastSerialLog = millis();
  resetButtonState();
}

void checkFallDetection() {
  if (!mpuReady) {
    return;
  }

  Wire.beginTransmission(MPU_ADDR);
  Wire.write(0x3B); // ACCEL_XOUT_H
  if (Wire.endTransmission(false) != 0) {
    return;
  }

  uint8_t count = Wire.requestFrom(MPU_ADDR, 6, true);
  if (count < 6) {
    return;
  }

  int16_t rawX = (Wire.read() << 8) | Wire.read();
  int16_t rawY = (Wire.read() << 8) | Wire.read();
  int16_t rawZ = (Wire.read() << 8) | Wire.read();

  float ax = rawX / 4096.0;
  float ay = rawY / 4096.0;
  float az = rawZ / 4096.0;

  float accelTotal = sqrt(ax * ax + ay * ay + az * az);
  unsigned long now = millis();

  if (accelTotal < FREEFALL_THRESH) {
    freeFallDetected = true;
    freeFallTime = now;
  }

  if (freeFallDetected && (now - freeFallTime < FREEFALL_WINDOW_MS)) {
    if (accelTotal > IMPACT_THRESH) {
      triggerFallAlert(accelTotal, false);
      freeFallDetected = false;
    }
  } else if (freeFallDetected && (now - freeFallTime >= FREEFALL_WINDOW_MS)) {
    freeFallDetected = false;
  }
}

void checkButton() {
  bool reading = digitalRead(BUTTON_PIN);
  unsigned long now = millis();

  if (reading != lastReading) {
    lastDebounceTime = now;
  }
  lastReading = reading;

  if ((now - lastDebounceTime) > DEBOUNCE_MS) {
    if (reading != stableButtonState) {
      stableButtonState = reading;

      // Bouton appuye (INPUT_PULLUP -> LOW)
      if (stableButtonState == LOW) {
        pressStartTime = now;
        longPressTriggered = false;
      }
      // Bouton relache (HIGH)
      else {
        if (!longPressTriggered) {
          clickCount++;
          if (clickCount == 1) {
            firstClickReleaseTime = now;
          } else if (clickCount >= 2) {
            Serial.println("BTN:DOUBLE");
            clickCount = 0;
            firstClickReleaseTime = 0;
          }
        }
      }
    }
  }

  // Appui long -> SOS manuel
  if (stableButtonState == LOW && !longPressTriggered && (now - pressStartTime >= LONG_PRESS_MS)) {
    longPressTriggered = true;
    clickCount = 0;
    firstClickReleaseTime = 0;
    triggerFallAlert(0.0, true);
  }

  // Delai expire apres 1 clic -> clic simple
  if (clickCount == 1 && stableButtonState == HIGH && (now - firstClickReleaseTime >= DOUBLE_CLICK_WINDOW_MS)) {
    Serial.println("BTN:SINGLE");
    clickCount = 0;
    firstClickReleaseTime = 0;
  }
}

float measureDistance() {
  digitalWrite(TRIG_PIN, LOW);
  delayMicroseconds(2);

  digitalWrite(TRIG_PIN, HIGH);
  delayMicroseconds(10);

  digitalWrite(TRIG_PIN, LOW);

  unsigned long duration = pulseIn(ECHO_PIN, HIGH, 30000);
  if (duration == 0) {
    return -1;
  }

  float d = duration * 0.0343 / 2.0;
  if (d > MAX_DISTANCE) {
    return -1;
  }
  return d;
}

VibrationMode getVibrationMode(float d) {
  if (d < 0 || d > MAX_DISTANCE) {
    return OFF;
  }
  if (d < DANGER_DISTANCE) {
    return CONTINUOUS;
  }
  if (d < MEDIUM_DISTANCE) {
    return MEDIUM;
  }
  return SLOW;
}

void updateVibration(VibrationMode newMode) {
  unsigned long now = millis();

  if (newMode != currentMode) {
    currentMode = newMode;
    patternStart = now;
  }

  switch (currentMode) {
    case OFF:
      digitalWrite(MOTOR_PIN, LOW);
      break;

    case SLOW:
      if ((now - patternStart) % SLOW_CYCLE < VIBRATION_ON) {
        digitalWrite(MOTOR_PIN, HIGH);
      } else {
        digitalWrite(MOTOR_PIN, LOW);
      }
      break;

    case MEDIUM:
      if ((now - patternStart) % MEDIUM_CYCLE < VIBRATION_ON) {
        digitalWrite(MOTOR_PIN, HIGH);
      } else {
        digitalWrite(MOTOR_PIN, LOW);
      }
      break;

    case CONTINUOUS:
      digitalWrite(MOTOR_PIN, HIGH);
      break;
  }
}

void logStatusIfNeeded() {
  unsigned long now = millis();
  bool modeChanged = (currentMode != lastLoggedMode);
  bool distChanged = (distance < 0 && lastLoggedDistance >= 0) ||
                     (distance >= 0 && lastLoggedDistance < 0) ||
                     (distance >= 0 && fabs(distance - lastLoggedDistance) >= 5.0);

  if ((modeChanged || distChanged) && (now - lastSerialLog >= SERIAL_LOG_INTERVAL_MS)) {
    lastSerialLog = now;
    lastLoggedMode = currentMode;
    lastLoggedDistance = distance;

    if (distance < 0) {
      Serial.println("Distance: Hors portee (> 150 cm) | Vibration: OFF");
    } else {
      Serial.print("Distance: ");
      Serial.print(distance, 1);
      Serial.print(" cm | Vibration: ");
      switch (currentMode) {
        case OFF:        Serial.println("OFF"); break;
        case SLOW:       Serial.println("LENTE (100-150 cm)"); break;
        case MEDIUM:     Serial.println("MOYENNE (50-100 cm)"); break;
        case CONTINUOUS: Serial.println("CONTINUE (< 50 cm)"); break;
      }
    }
  }
}

void setup() {
  Serial.begin(9600);

  pinMode(TRIG_PIN, OUTPUT);
  pinMode(ECHO_PIN, INPUT);
  pinMode(MOTOR_PIN, OUTPUT);
  pinMode(ALERT_LED_PIN, OUTPUT);
  pinMode(BUTTON_PIN, INPUT_PULLUP);

  digitalWrite(MOTOR_PIN, LOW);
  digitalWrite(ALERT_LED_PIN, LOW);

  Wire.begin();
  mpuReady = initMPU6050();

  Serial.println("=== SYSTEME D'ASSISTANCE DEMARRE ===");
  if (mpuReady) {
    Serial.println("[OK] MPU-6050 detecte et calibre (+-8g).");
  } else {
    Serial.println("[ERREUR] MPU-6050 non detecte ! Verifiez SDA (A4) et SCL (A5).");
  }
}

void loop() {
  checkButton();
  checkFallDetection();

  distance = measureDistance();
  VibrationMode mode = getVibrationMode(distance);
  updateVibration(mode);

  logStatusIfNeeded();

  delay(20);
}
