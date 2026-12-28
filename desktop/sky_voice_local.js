'use strict';

(() => {
    const protocol = 'tabrin.speech.v1';
    const sampleRate = 16000;
    const maxSocketBuffer = 32768;
    const startupMs = 10000;
    const idleAudioMs = 2000;
    const maxCaptureMs = 30000;
    const flushMs = 1000;
    const finishMs = 5000;
    const serverErrors = {
        unavailable:'service-not-allowed', 'no-speech':'no-speech', invalid:'network', busy:'service-not-allowed'
    };

    function focused() {
        return !document.hidden && document.hasFocus();
    }

    function socketUrl() {
        const url = new URL('/api/skydrive/speech',window.location.href);
        if (url.protocol !== 'http:' && url.protocol !== 'https:') throw new TypeError('Invalid page protocol');
        url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
        return url.href;
    }

    function stopTracks(stream) {
        for (const track of stream?.getTracks() ?? []) track.stop();
    }

    function permissionWatch(status) {
        let granted = false, revoked = false;
        return {status, get revoked() {
            const state = status.state;
            if (state === 'granted') granted = true;
            if (state === 'denied' || (granted && state === 'prompt')) revoked = true;
            return revoked;
        }};
    }

    const item = function(index) { return this[index] ?? null; };
    function speechResult(text, final) {
        const result = Object.assign([{transcript:text,confidence:0}],{isFinal:final,item});
        return Object.assign([result],{item});
    }

    class TabrinLocalSpeech {
        #run = null;
        lang = 'ru-RU';
        continuous = false;
        interimResults = false;
        maxAlternatives = 1;
        get processLocally() { return true; }
        set processLocally(value) {
            if (!value) throw new DOMException('Local speech is required','NotSupportedError');
        }
        onaudiostart = null;
        onspeechend = null;
        onaudioend = null;
        onresult = null;
        onerror = null;
        onend = null;

        start() {
            if (this.#run) throw new DOMException('Speech recognition already started','InvalidStateError');
            const run = {phase:'opening',packetSeq:0,resultSeq:-1,audioActive:false};
            this.#run = run;
            if (!focused()) { this.#finish(run,'aborted','focus-lost'); return; }
            if (!/^ru(?:-ru)?$/i.test(this.lang)) {
                this.#finish(run,'language-not-supported','language');
                return;
            }
            if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext || !window.AudioWorkletNode || !window.WebSocket) {
                this.#finish(run,'service-not-allowed','unsupported');
                return;
            }
            run.checkFocus = () => { if (!focused()) this.#finish(run,'aborted','focus-lost'); };
            run.blur = () => this.#finish(run,'aborted','focus-lost');
            run.leave = () => this.#finish(run,'aborted','pagehide');
            window.addEventListener('blur',run.blur);
            window.addEventListener('pagehide',run.leave);
            document.addEventListener('visibilitychange',run.checkFocus);
            this.#deadline(run,startupMs,'network','startup-timeout');
            try {
                run.context = new window.AudioContext({sampleRate});
                if (run.context.sampleRate !== sampleRate || !run.context.audioWorklet) {
                    this.#finish(run,'audio-capture','sample-rate');
                    return;
                }
                run.resumed = run.context.resume();
                run.resumed.catch(() => this.#finish(run,'audio-capture','audio-context'));
                run.socket = new window.WebSocket(socketUrl(),protocol);
                run.socket.onopen = () => {
                    if (run.socket.protocol !== protocol) this.#finish(run,'network','subprotocol');
                };
                run.socket.onmessage = event => this.#receive(run,event.data);
                run.socket.onerror = () => this.#finish(run,'network','socket-error');
                run.socket.onclose = () => this.#finish(run,'network','socket-closed');
            } catch {
                this.#finish(run,'service-not-allowed','startup');
            }
        }

        stop() {
            const run = this.#run;
            if (!run || run.phase === 'ended' || run.phase === 'flushing' || run.phase === 'finishing') return;
            if (run.phase !== 'recording') {
                this.#finish(run,'no-speech','stopped-before-capture');
                return;
            }
            run.phase = 'flushing';
            clearTimeout(run.idleTimer);
            this.#disconnectInput(run);
            this.#deadline(run,flushMs,'audio-capture','flush-timeout');
            this.#audioEnd(run);
            if (!this.#active(run)) return;
            try { run.node.port.postMessage('flush'); }
            catch { this.#finish(run,'audio-capture','worklet'); }
        }

        abort() {
            if (this.#run) this.#finish(this.#run,'aborted','abort');
        }

        #active(run) {
            return this.#run === run && run.phase !== 'ended';
        }

        #emit(type, fields = {}) {
            try { this['on'+type]?.call(this,{type,timeStamp:performance.now(),...fields}); } catch {}
        }

        #deadline(run, delay, error, reason) {
            clearTimeout(run.timer);
            run.timer = setTimeout(() => this.#finish(run,error,reason),delay);
        }

        #expectAudio(run) {
            clearTimeout(run.idleTimer);
            run.idleTimer = setTimeout(() => this.#finish(run,'audio-capture','no-audio'),idleAudioMs);
        }

        #canDeliver(run) {
            if (!this.#active(run)) return false;
            if (!focused()) this.#finish(run,'aborted','focus-lost');
            else if (run.permission?.revoked) this.#finish(run,'not-allowed','permission-revoked');
            else if (run.stream?.getAudioTracks().some(track => track.readyState === 'ended' || track.muted)) {
                this.#finish(run,'audio-capture','device-lost');
            }
            return this.#active(run);
        }

        #receive(run, raw) {
            if (!this.#canDeliver(run)) return;
            let message;
            try { message = JSON.parse(typeof raw === 'string' ? raw : 'null'); } catch {}
            if (!message || typeof message !== 'object') { this.#finish(run,'network','invalid-response'); return; }
            if (message.type === 'error') {
                if (message.session != null && message.session !== run.session) return;
                const reason = Object.hasOwn(serverErrors,message.error) ? message.error : 'invalid-response';
                this.#finish(run,serverErrors[reason] ?? 'network',reason);
                return;
            }
            if (message.type === 'ready') {
                if (run.phase !== 'opening') return;
                if (typeof message.session !== 'string' || !message.session) {
                    this.#finish(run,'network','invalid-session');
                    return;
                }
                run.session = message.session;
                run.phase = 'starting';
                void this.#startAudio(run);
                return;
            }
            const final = message.type === 'final';
            if (message.session !== run.session || !['recording','flushing','finishing'].includes(run.phase)
                || (!final && message.type !== 'partial') || !Number.isSafeInteger(message.seq) || message.seq < 0
                || message.seq < run.resultSeq || (!final && message.seq === run.resultSeq)) return;
            if (typeof message.text !== 'string' || !Number.isFinite(message.at_ms) || message.at_ms < 0) {
                this.#finish(run,'network','invalid-response');
                return;
            }
            if (message.seq === run.resultSeq && message.at_ms < run.resultAt) return;
            run.resultSeq = message.seq;
            run.resultAt = message.at_ms;
            const result = {resultIndex:0,results:speechResult(message.text,final),session:run.session,
                seq:message.seq,at_ms:message.at_ms};
            if (Number.isFinite(run.audioOrigin) && Number.isFinite(message.end_ms) && message.end_ms >= 0) {
                result.speechEndTime = run.audioOrigin+message.end_ms;
                result.results[0].speechEndTime = result.speechEndTime;
            }
            if (final) {
                if (!message.text.trim()) this.#finish(run,'no-speech','empty-final');
                else this.#finish(run,null,null,result);
            } else if (this.interimResults) {
                this.#emit('result',{...result,permission:run.permission});
            }
        }

        async #startAudio(run) {
            try {
                await Promise.all([run.resumed,run.context.audioWorklet.addModule('/sky_audio_worklet.js')]);
                if (!this.#active(run)) return;
                if (!focused()) { this.#finish(run,'aborted','focus-lost'); return; }
                const stream = await navigator.mediaDevices.getUserMedia({audio:{channelCount:1},video:false});
                if (!this.#active(run)) { stopTracks(stream); return; }
                run.stream = stream;
                if (!focused()) { this.#finish(run,'aborted','focus-lost'); return; }
                const tracks = stream.getAudioTracks();
                if (!tracks.length || tracks.some(track => track.readyState === 'ended')) {
                    this.#finish(run,'audio-capture','device-ended');
                    return;
                }
                run.captureLost = () => this.#finish(run,'audio-capture','device-lost');
                for (const track of tracks) {
                    track.addEventListener('ended',run.captureLost);
                    track.addEventListener('mute',run.captureLost);
                }
                await this.#watchPermission(run);
                if (!this.#canDeliver(run)) return;
                run.source = run.context.createMediaStreamSource(stream);
                run.node = new window.AudioWorkletNode(run.context,'tabrin-pcm16',{
                    channelCount:1,channelCountMode:'explicit',numberOfInputs:1,numberOfOutputs:1,outputChannelCount:[1]
                });
                run.node.port.onmessage = event => this.#worklet(run,event.data);
                run.node.onprocessorerror = () => this.#finish(run,'audio-capture','worklet');
                run.source.connect(run.node);
                run.node.connect(run.context.destination);
                run.phase = 'recording';
                run.audioActive = true;
                this.#deadline(run,maxCaptureMs,'no-speech','capture-timeout');
                this.#expectAudio(run);
                this.#emit('audiostart');
            } catch (error) {
                const reason = error?.name === 'NotFoundError' ? 'device-missing' : 'capture-start';
                this.#finish(run,error?.name === 'NotAllowedError' ? 'not-allowed' : 'audio-capture',reason);
            }
        }

        async #watchPermission(run) {
            try {
                if (!this.#active(run)) return;
                const permission = await navigator.permissions?.query({name:'microphone'});
                if (!permission || !this.#active(run)) return;
                run.permission = permissionWatch(permission);
                run.permissionChanged = () => {
                    if (run.permission.revoked) this.#finish(run,'not-allowed','permission-revoked');
                };
                permission.addEventListener('change',run.permissionChanged);
                run.permissionChanged();
            } catch {}
        }

        #worklet(run, message) {
            if (!['recording','flushing'].includes(run.phase) || !this.#canDeliver(run)) return;
            if (message?.type === 'overflow') {
                this.#finish(run,'network','backpressure');
                return;
            }
            if (message?.type === 'flushed' && run.phase === 'flushing') {
                run.phase = 'finishing';
                this.#closeContext(run);
                this.#deadline(run,finishMs,'network','final-timeout');
                this.#send(run,'finish',6);
                return;
            }
            const pcm = message?.pcm;
            if (message?.type !== 'pcm' || !(pcm instanceof ArrayBuffer) || !pcm.byteLength
                || pcm.byteLength > 3200 || pcm.byteLength % 2 !== 0 || !Number.isSafeInteger(message.startFrame)
                || message.startFrame < 0) {
                this.#finish(run,'audio-capture','invalid-pcm');
                return;
            }
            if (run.phase === 'recording') this.#expectAudio(run);
            run.audioOrigin ??= performance.now()+(message.startFrame/sampleRate-run.context.currentTime)*1000;
            const packet = new ArrayBuffer(4+pcm.byteLength);
            new DataView(packet).setUint32(0,++run.packetSeq,true);
            new Uint8Array(packet,4).set(new Uint8Array(pcm));
            if (this.#send(run,packet,packet.byteLength)) run.node.port.postMessage('ack');
        }

        #send(run, data, size) {
            if (run.socket.readyState !== window.WebSocket.OPEN) {
                this.#finish(run,'network','socket-closed');
                return false;
            }
            if (run.socket.bufferedAmount+size > maxSocketBuffer) {
                this.#finish(run,'network','backpressure');
                return false;
            }
            try { run.socket.send(data); return true; }
            catch { this.#finish(run,'network','socket-error'); return false; }
        }

        #disconnectInput(run) {
            clearTimeout(run.idleTimer);
            if (run.captureLost) {
                for (const track of run.stream.getAudioTracks()) {
                    track.removeEventListener('ended',run.captureLost);
                    track.removeEventListener('mute',run.captureLost);
                }
            }
            run.captureLost = undefined;
            run.source?.disconnect();
            run.source = undefined;
            stopTracks(run.stream);
            run.stream = undefined;
        }

        #closeContext(run) {
            if (run.node) {
                run.node.port.onmessage = null;
                run.node.port.close();
                run.node.onprocessorerror = null;
                run.node.disconnect();
                run.node = undefined;
            }
            if (run.context) {
                try { run.context.close().catch(() => {}); } catch {}
                run.context = undefined;
            }
        }

        #audioEnd(run) {
            if (!run.audioActive) return;
            run.audioActive = false;
            this.#emit('audioend');
        }

        #finish(run, error, reason, result) {
            if (!this.#active(run)) return;
            run.phase = 'ended';
            clearTimeout(run.timer);
            if (run.blur) {
                window.removeEventListener('blur',run.blur);
                window.removeEventListener('pagehide',run.leave);
                document.removeEventListener('visibilitychange',run.checkFocus);
            }
            if (run.permissionChanged) run.permission.status.removeEventListener('change',run.permissionChanged);
            this.#disconnectInput(run);
            this.#closeContext(run);
            if (run.socket) {
                const socket = run.socket;
                socket.onopen = socket.onmessage = socket.onerror = socket.onclose = null;
                try { socket.close(); } catch {}
                run.socket = undefined;
            }
            if (result) {
                const timing = Object.hasOwn(result,'speechEndTime') ? {speechEndTime:result.speechEndTime} : {};
                this.#emit('speechend',timing);
            }
            this.#audioEnd(run);
            if (result && run.permission?.revoked) this.#emit('error',{error:'not-allowed',reason:'permission-revoked'});
            else if (result && focused()) this.#emit('result',{...result,permission:run.permission});
            else if (result) this.#emit('error',{error:'aborted',reason:'focus-lost'});
            else if (error) this.#emit('error',{error,reason});
            this.#run = null;
            this.#emit('end');
        }
    }

    window.TabrinLocalSpeech = TabrinLocalSpeech;
})();
