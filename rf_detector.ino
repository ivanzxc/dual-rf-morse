const int PIN_RF = A0;
int smoothValue = 0;
int peakValue = 0;
unsigned long lastDecay = 0;

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("RF|BOOT=1");
}

void loop() {
  int raw = analogRead(PIN_RF);
  smoothValue = (smoothValue * 8 + raw * 2) / 10;

  if (smoothValue > peakValue) peakValue = smoothValue;
  if (millis() - lastDecay > 40) {
    lastDecay = millis();
    if (peakValue > 0) peakValue--;
  }

  Serial.print("RF|RAW=");
  Serial.print(raw);
  Serial.print("|SMOOTH=");
  Serial.print(smoothValue);
  Serial.print("|PEAK=");
  Serial.println(peakValue);

  delay(20);
}
