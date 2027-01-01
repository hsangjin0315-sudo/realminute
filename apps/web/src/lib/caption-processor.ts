export const captionProcessor = String.raw`
class CaptionPCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.size = Math.min(Math.round(sampleRate / 2), 24576);
    this.pool = Array.from({ length: 3 }, () => new ArrayBuffer(this.size * 2));
    this.current = null;
    this.index = 0;
    this.position = 0;
    this.sequence = 0;
    this.start = 0;
    this.port.onmessage = ({ data }) => {
      if (data instanceof ArrayBuffer && data.byteLength === this.size * 2 && this.pool.length < 3) {
        this.pool.push(data);
      }
    };
  }
  process(inputs, outputs) {
    for (const channels of outputs) for (const channel of channels) channel.fill(0);
    const channels = inputs[0];
    if (!channels || !channels.length) return true;
    for (let i = 0; i < channels[0].length; i++) {
      if (!this.current && this.pool.length) {
        this.current = new DataView(this.pool.pop());
        this.index = 0;
        this.start = this.position;
      }
      if (this.current) {
        let value = 0;
        for (const channel of channels) value += Number.isFinite(channel[i]) ? channel[i] : 0;
        value = Math.max(-1, Math.min(1, value / channels.length));
        this.current.setInt16(this.index++ * 2, Math.round(value * 32767), true);
      }
      this.position++;
      if (this.current && this.index === this.size) {
        const buffer = this.current.buffer;
        this.port.postMessage({ buffer, sequence: this.sequence++, offset: this.start }, [buffer]);
        this.current = null;
      }
    }
    return true;
  }
}
registerProcessor('caption-pcm', CaptionPCM);
`;
