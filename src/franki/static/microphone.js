// Convert the browser's native mono stream to 20 ms frames of 16 kHz PCM16LE.
// Preserve the fractional position across blocks, including on 44.1 kHz devices.
class FrankiMicrophone extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frame = new DataView(new ArrayBuffer(640));
    this.offset = this.phase = this.sum = this.count = 0;
    this.port.onmessage = () => { this.stopped = true; };
  }
  process(inputs) {
    if (this.stopped) return false;
    const channel = inputs[0][0];
    if (!channel) return true;
    for (const sample of channel) {
      this.sum += sample;
      this.count++;
      this.phase += 16000;
      if (this.phase < sampleRate) continue;
      this.phase -= sampleRate;
      const value = Math.round(this.sum / this.count * 32768);
      this.count = this.sum = 0;
      this.frame.setInt16(this.offset, Math.max(-32768, Math.min(32767, value)), true);
      this.offset += 2;
      if (this.offset === this.frame.byteLength) {
        this.port.postMessage(this.frame.buffer);
        this.offset = 0;
      }
    }
    return true;
  }
}
registerProcessor('franki-microphone', FrankiMicrophone);
