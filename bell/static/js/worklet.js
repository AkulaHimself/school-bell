// AudioWorklet: отдаёт главному потоку «сырые» кадры микрофона (128 отсчётов, Float32).
class PcmTap extends AudioWorkletProcessor {
  constructor() {
    super();
    this.muted = false;
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    // буфер переиспользуется движком — копируем
    if (channel && channel.length) this.port.postMessage(channel.slice(0));
    return true;
  }
}

registerProcessor("pcm-tap", PcmTap);
