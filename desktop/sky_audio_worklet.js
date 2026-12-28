'use strict';

class TabrinPcm16 extends AudioWorkletProcessor {
    constructor() {
        super();
        this.buffer = new ArrayBuffer(3200);
        this.view = new DataView(this.buffer);
        this.length = 0;
        this.pending = 0;
        this.startFrame = null;
        this.accepting = true;
        this.port.onmessage = ({data}) => {
            if (data === 'ack' && this.pending) this.pending--;
            if (data !== 'flush' || !this.accepting) return;
            this.accepting = false;
            if (!this.length || this.sendChunk()) this.port.postMessage({type:'flushed'});
        };
    }

    sendChunk() {
        if (this.pending >= 8) {
            this.accepting = false;
            this.port.postMessage({type:'overflow'});
            return false;
        }
        const pcm = this.length === 1600 ? this.buffer : this.buffer.slice(0,this.length*2);
        this.port.postMessage({type:'pcm',pcm,startFrame:this.startFrame},[pcm]);
        this.pending++;
        this.buffer = new ArrayBuffer(3200);
        this.view = new DataView(this.buffer);
        this.length = 0;
        return true;
    }

    process(inputs, outputs) {
        for (const output of outputs) for (const channel of output) channel.fill(0);
        const channels = inputs[0];
        if (!this.accepting || !channels?.[0]?.length) return true;
        this.startFrame ??= currentFrame;
        for (let index = 0; index < channels[0].length; index++) {
            let mixed = 0;
            for (const channel of channels) mixed += Number.isFinite(channel[index]) ? channel[index] : 0;
            const sample = Math.max(-1,Math.min(1,mixed/channels.length));
            this.view.setInt16(this.length*2,Math.round(sample*(sample < 0 ? 32768 : 32767)),true);
            this.length++;
            if (this.length === 1600 && !this.sendChunk()) break;
        }
        return true;
    }
}

registerProcessor('tabrin-pcm16',TabrinPcm16);
