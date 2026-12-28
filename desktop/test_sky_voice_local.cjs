'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname,'sky_voice_local.js'),'utf8');
const workletSource = fs.readFileSync(path.join(__dirname,'sky_audio_worklet.js'),'utf8');
const settle = () => new Promise(resolve => setImmediate(resolve));

class Events {
    listeners = new Map();
    addEventListener(type, handler) {
        if (!this.listeners.has(type)) this.listeners.set(type,new Set());
        this.listeners.get(type).add(handler);
    }
    removeEventListener(type, handler) { this.listeners.get(type)?.delete(handler); }
    fire(type) { for (const handler of [...(this.listeners.get(type) ?? [])]) handler(); }
}

function microphone() {
    const track = Object.assign(new Events(),{readyState:'live',stops:0});
    track.stop = () => { track.stops++; track.readyState = 'ended'; };
    return {track,getTracks:() => [track],getAudioTracks:() => [track]};
}

function fixture({getMedia, query, url = 'http://127.0.0.1:8094/skydrive?x=3', rate = 16000, focused = true} = {}) {
    const media = [], contexts = [], nodes = [], sockets = [], events = [], timers = new Map();
    const stream = microphone();
    const permission = Object.assign(new Events(),{state:'granted'});
    const document = Object.assign(new Events(),{hidden:false,hasFocus:() => focused});

    class Context {
        constructor(options) {
            assert.equal(options.sampleRate,16000);
            this.sampleRate = rate;
            this.currentTime = 0.2;
            this.destination = {};
            this.closes = 0;
            this.modules = [];
            this.audioWorklet = {addModule:async name => { this.modules.push(name); }};
            contexts.push(this);
        }
        async resume() {}
        async close() { this.closes++; }
        createMediaStreamSource() {
            return {connect:node => { this.connectedNode = node; },disconnect:() => { this.connectedNode = null; }};
        }
    }

    class Node {
        constructor(context, name, options) {
            assert.equal(name,'tabrin-pcm16');
            assert.equal(options.channelCount,1);
            assert.equal(options.outputChannelCount[0],1);
            this.context = context;
            this.commands = [];
            this.port = {
                postMessage:command => this.commands.push(command),
                close:() => { this.port.closed = true; },
            };
            nodes.push(this);
        }
        connect(destination) { assert.equal(destination,this.context.destination); }
        disconnect() {}
        send(data) { this.port.onmessage?.({data}); }
    }

    class Socket {
        static OPEN = 1;
        constructor(address, protocol) {
            this.address = address;
            this.requestedProtocol = protocol;
            this.readyState = 0;
            this.bufferedAmount = 0;
            this.writes = [];
            this.closes = 0;
            sockets.push(this);
        }
        open(protocol = this.requestedProtocol) {
            this.readyState = Socket.OPEN;
            this.protocol = protocol;
            this.onopen?.();
        }
        receive(data) { this.onmessage?.({data:JSON.stringify(data)}); }
        close() { this.closes++; this.readyState = 3; }
        send(data) { this.writes.push(data); }
    }

    const window = Object.assign(new Events(),{
        location:{href:url},AudioContext:Context,AudioWorkletNode:Node,WebSocket:Socket,
    });
    let nextTimer = 0;
    vm.runInNewContext(source,{
        window, document, URL, DOMException, ArrayBuffer, Uint8Array, DataView,
        navigator:{
            mediaDevices:{getUserMedia:constraints => {
                media.push(constraints);
                return getMedia ? getMedia() : Promise.resolve(stream);
            }},
            permissions:{query:query ?? (async () => permission)},
        },
        performance:{now:() => 1000},
        setTimeout:(callback,ms) => {
            timers.set(++nextTimer,{callback,ms});
            return nextTimer;
        },
        clearTimeout:id => timers.delete(id),
    });
    const speech = new window.TabrinLocalSpeech();
    for (const type of ['audiostart','speechend','audioend','result','error','end']) {
        speech['on'+type] = event => events.push(event);
    }
    function expire(delay) {
        const entry = [...timers].find(([,timer]) => timer.ms === delay);
        assert.ok(entry,'timer '+delay+' exists');
        const [id,{callback}] = entry;
        timers.delete(id);
        callback();
    }
    async function ready(session = 'session-1') {
        const socket = sockets.at(-1);
        socket.open();
        socket.receive({type:'ready',session});
        await settle();
        return socket;
    }
    return {media,contexts,nodes,sockets,events,timers,stream,permission,window,document,speech,ready,expire,
        types:() => events.map(event => event.type),results:() => events.filter(event => event.type === 'result')};
}

function pcm(samples, startFrame = 1600) {
    const data = new ArrayBuffer(samples.length*2);
    const view = new DataView(data);
    samples.forEach((value,index) => view.setInt16(index*2,value,true));
    return {type:'pcm',pcm:data,startFrame};
}

function message(type, seq, overrides={}) {
    return {type,session:'session-1',seq,at_ms:100,text:'first',end_ms:null,...overrides};
}

test('explicit start waits for ready; PCM and result timestamps share the capture origin', async () => {
    const local = fixture();
    const {speech,sockets,media,contexts,nodes,stream} = local;
    assert.equal(sockets.length,0);
    assert.ok('processLocally' in Object.getPrototypeOf(speech));
    speech.processLocally = true;
    assert.throws(() => { speech.processLocally = false; },{name:'NotSupportedError'});
    speech.interimResults = true;
    speech.start();
    assert.throws(() => speech.start(),{name:'InvalidStateError'});
    const socket = sockets[0];
    assert.equal(socket.address,'ws://127.0.0.1:8094/api/skydrive/speech');
    assert.equal(socket.requestedProtocol,'tabrin.speech.v1');
    assert.equal(media.length,0);
    await local.ready();
    assert.deepEqual(contexts[0].modules,['/sky_audio_worklet.js']);
    assert.equal(media[0].audio.channelCount,1);
    nodes[0].send(pcm([-32768,0,32767]));
    nodes[0].send(pcm([42]));
    assert.deepEqual(socket.writes.map(packet => [...new Uint8Array(packet)]),[
        [1,0,0,0,0,128,0,0,255,127],[2,0,0,0,42,0],
    ]);
    socket.receive(message('partial',1,{text:'second',end_ms:30}));
    socket.receive(message('partial',1,{text:'duplicate'}));
    socket.receive(message('final',2,{session:'old-session'}));
    socket.receive(message('final',1,{at_ms:99}));
    socket.receive(message('final',1,{end_ms:60}));
    socket.receive(message('final',2));
    assert.deepEqual(local.types(),['audiostart','result','speechend','audioend','result','end']);
    const [partial,final] = local.results();
    assert.equal(partial.results.item(0).item(0).transcript,'second');
    assert.equal(partial.results[0].isFinal,false);
    assert.equal(partial.speechEndTime,930);
    assert.equal(final.results[0].isFinal,true);
    assert.equal(final.results[0][0].transcript,'first');
    assert.equal(final.speechEndTime,960);
    assert.equal(final.results[0].speechEndTime,960);
    assert.equal(stream.track.stops,1);
    assert.equal(contexts[0].closes,1);
    assert.equal(socket.closes,1);
    assert.equal(nodes[0].port.closed,true);
    assert.equal(local.timers.size,0);
});

test('stop closes input immediately and flushes a short chunk before finish', async () => {
    const local = fixture();
    local.speech.start();
    const socket = await local.ready();
    const node = local.nodes[0];
    node.send(pcm([12]));
    socket.receive(message('partial',1));
    assert.equal(local.results().length,0);
    local.speech.stop();
    local.speech.stop();
    assert.equal(local.stream.track.stops,1);
    assert.equal(local.contexts[0].connectedNode,null);
    assert.deepEqual(node.commands,['ack','flush']);
    node.send(pcm([42,43]));
    node.send({type:'flushed'});
    assert.equal(local.contexts[0].closes,1);
    assert.deepEqual(socket.writes.map(packet => typeof packet === 'string' ? packet : [...new Uint8Array(packet)]),[
        [1,0,0,0,12,0],[2,0,0,0,42,0,43,0],'finish',
    ]);
    socket.receive(message('final',2));
    assert.deepEqual(local.types(),['audiostart','audioend','speechend','result','end']);
    assert.equal(Object.hasOwn(local.results()[0],'speechEndTime'),false);
    assert.equal(socket.closes,1);
});

test('focus loss, tab close and audio track loss release resources and discard late messages', async () => {
    const losses = [
        ['focus-lost',local => local.window.fire('blur')],
        ['focus-lost',local => { local.document.hidden = true; local.document.fire('visibilitychange'); }],
        ['pagehide',local => local.window.fire('pagehide')],
        ['device-lost',local => local.stream.track.fire('ended')],
        ['device-lost',local => local.stream.track.fire('mute')],
        ['permission-revoked',local => { local.permission.state = 'denied'; local.permission.fire('change'); }],
        ['permission-revoked',local => { local.permission.state = 'prompt'; local.permission.fire('change'); }],
    ];
    for (const [reason,lose] of losses) {
        const local = fixture();
        local.speech.start();
        const socket = await local.ready();
        const lateSocket = socket.onmessage;
        const lateAudio = local.nodes[0].port.onmessage;
        lose(local);
        lateAudio({data:pcm([7])});
        lateSocket({data:JSON.stringify(message('final',2))});
        assert.deepEqual(socket.writes,[],reason);
        assert.equal(local.results().length,0,reason);
        assert.deepEqual(local.types(),['audiostart','audioend','error','end'],reason);
        assert.equal(local.events.at(-2).reason,reason);
        assert.equal(local.stream.track.stops,1,reason);
        assert.equal(local.contexts[0].closes,1,reason);
        assert.equal(socket.closes,1,reason);
        assert.equal(local.timers.size,0);
    }
});

test('permission reset blocks a final result before the change event without blocking a prompt-only browser', async () => {
    for (const wasGranted of [true,false]) {
        const local = fixture();
        if (!wasGranted) local.permission.state = 'prompt';
        local.speech.start();
        const socket = await local.ready();
        local.permission.state = 'prompt';
        socket.receive(message('final',0));
        assert.equal(local.results().length,wasGranted ? 0 : 1);
        assert.equal(local.stream.track.stops,1);
        assert.equal(socket.closes,1);
    }
});

test('an absent microphone is distinct from permission denial', async () => {
    const local = fixture({getMedia:async () => { throw new DOMException('No input','NotFoundError'); }});
    local.speech.start();
    const socket = await local.ready();
    assert.equal(local.events.find(event=>event.type==='error').reason,'device-missing');
    assert.equal(socket.closes,1);
    assert.equal(socket.writes.length,0);
});

test('a permission grant observed during audio delivery is remembered before change fires', async () => {
    const local = fixture();
    local.permission.state = 'prompt';
    local.speech.start();
    const socket = await local.ready();
    local.permission.state = 'granted';
    local.nodes[0].send(pcm([17]));
    local.permission.state = 'prompt';
    local.nodes[0].send(pcm([29]));
    socket.receive(message('final',1));
    assert.equal(socket.writes.length,1);
    assert.equal(local.results().length,0);
    assert.equal(local.events.at(-2).reason,'permission-revoked');
});

test('a buffered partial shares permission transitions observed by later audio packets', async () => {
    const local = fixture();
    local.permission.state='prompt';
    local.speech.interimResults=true;
    local.speech.start();
    const socket=await local.ready();
    socket.receive(message('partial',0));
    const [partial]=local.results();
    assert.equal(partial.permission.revoked,false);
    local.permission.state='granted';
    local.nodes[0].send(pcm([17]));
    local.permission.state='prompt';
    assert.equal(partial.permission.revoked,true);
    local.permission.state='granted';
    socket.receive(message('final',1));
    assert.equal(local.results().length,1);
    assert.equal(socket.closes,1);
});

test('delayed permission lookup cannot race capture, release, cancellation or late results', async () => {
    for (const action of ['stop','abort','deny','timeout']) {
        let resolve;
        const local = fixture({query:()=>new Promise(done=>{resolve=done;})});
        local.speech.start();
        const socket = await local.ready();
        const late = socket.onmessage;
        assert.equal(local.nodes.length,0);
        if (action==='timeout') local.expire(10000);
        else if (action!=='deny') local.speech[action]();
        local.permission.state = 'denied';
        resolve(local.permission);
        await settle();
        late({data:JSON.stringify(message('final',0))});
        assert.equal(local.nodes.length,0);
        assert.equal(local.stream.track.stops,1);
        assert.equal(socket.closes,1);
        assert.equal(socket.writes.length,0);
        assert.equal(local.results().length,0);
    }
});

test('permission revoked after stop still invalidates the late final', async () => {
    const local = fixture();
    local.speech.start();
    const socket = await local.ready();
    local.speech.stop();
    local.nodes[0].send({type:'flushed'});
    assert.deepEqual(socket.writes,['finish']);
    local.permission.state = 'denied';
    local.permission.fire('change');
    socket.receive(message('final',1));
    assert.equal(local.results().length,0);
    assert.equal(local.events.at(-2).reason,'permission-revoked');
    assert.equal(socket.closes,1);
});

test('abort and an early stop close a pending media request when its track arrives late', async () => {
    for (const method of ['abort','stop']) {
        let resolve;
        const media = new Promise(accept => { resolve = accept; });
        const pending = microphone();
        const local = fixture({getMedia:() => media});
        local.speech.start();
        const oldSocket = await local.ready();
        const lateMessage = oldSocket.onmessage;
        local.speech[method]();
        assert.equal(oldSocket.closes,1);
        assert.equal(local.contexts[0].closes,1);
        local.speech.start();
        resolve(pending);
        await settle();
        lateMessage({data:JSON.stringify(message('final',1))});
        assert.equal(pending.track.stops,1);
        assert.equal(local.results().length,0);
        assert.equal(local.nodes.length,0);
        assert.equal(local.sockets[1].closes,0);
        local.speech.abort();
    }
});

test('socket buffer and worklet overflow cancel cleanly without sending more audio', async () => {
    for (const driver of ['socket','worklet']) {
        const local = fixture();
        local.speech.start();
        const socket = await local.ready();
        if (driver === 'socket') {
            socket.bufferedAmount = 32768;
            local.nodes[0].send(pcm([1]));
        } else {
            local.nodes[0].send({type:'overflow'});
        }
        assert.equal(local.events.at(-2).reason,'backpressure');
        assert.equal(local.stream.track.stops,1);
        assert.deepEqual(socket.writes,[]);
    }
});

test('startup, audio, flush and final waits expire and discard unconfirmed speech', async () => {
    for (const [delay,reason,phase] of [
        [10000,'startup-timeout','opening'],[2000,'no-audio','recording'],
        [30000,'capture-timeout','recording'],[1000,'flush-timeout','flushing'],[5000,'final-timeout','finishing'],
    ]) {
        const local = fixture();
        local.speech.start();
        if (phase !== 'opening') await local.ready();
        if (phase === 'flushing' || phase === 'finishing') local.speech.stop();
        if (phase === 'finishing') local.nodes[0].send({type:'flushed'});
        local.expire(delay);
        assert.equal(local.events.at(-2).reason,reason);
        assert.equal(local.results().length,0);
        assert.equal(local.sockets[0].closes,1);
        assert.equal(local.contexts[0].closes,1);
        assert.equal(local.timers.size,0);
    }
});

test('missing focus, unsupported rate and missing subprotocol fail without microphone access', () => {
    for (const options of [{rate:48000},{focused:false},{}]) {
        const local = fixture(options);
        local.speech.start();
        local.sockets[0]?.open('');
        assert.equal(local.media.length,0);
        assert.deepEqual(local.types(),['error','end']);
        assert.equal(local.timers.size,0);
    }
});

test('server errors expose the original reason and browser-style error names', async () => {
    for (const [reason,error] of [
        ['unavailable','service-not-allowed'],['no-speech','no-speech'],['invalid','network'],['busy','service-not-allowed'],
    ]) {
        const local = fixture();
        local.speech.start();
        const socket = await local.ready();
        socket.receive({type:'error',error:reason});
        assert.equal(local.events.at(-2).error,error);
        assert.equal(local.events.at(-2).reason,reason);
        assert.equal(local.stream.track.stops,1);
    }
});

function worklet() {
    let Processor;
    class Base {
        constructor() {
            this.messages = [];
            this.port = {postMessage:(data,transfer) => this.messages.push({data,transfer})};
        }
    }
    const scope = {
        ArrayBuffer,DataView,currentFrame:320,AudioWorkletProcessor:Base,
        registerProcessor:(name, implementation) => { assert.equal(name,'tabrin-pcm16'); Processor = implementation; },
    };
    vm.runInNewContext(workletSource,scope);
    const processor = new Processor();
    const feed = channels => {
        const output = new Float32Array(channels[0].length).fill(0.75);
        processor.process([channels],[[output]]);
        assert.ok(output.every(sample => sample === 0));
        scope.currentFrame += channels[0].length;
    };
    const command = data => processor.port.onmessage({data});
    return {processor,feed,command};
}

test('worklet emits exactly 1600 little-endian mono samples, then the short tail, and never plays input', () => {
    const {processor,feed,command} = worklet();
    const left = new Float32Array(128).fill(0.5);
    const right = new Float32Array(128).fill(0.5);
    left[1] = right[1] = -1;
    left[2] = right[2] = 2;
    left[3] = right[3] = NaN;
    for (let index = 0; index < 12; index++) feed([left,right]);
    assert.equal(processor.messages.length,0);
    feed([left,right]);
    const first = processor.messages[0];
    assert.equal(first.data.type,'pcm');
    assert.equal(first.data.pcm.byteLength,3200);
    assert.equal(first.data.startFrame,320);
    assert.equal(first.transfer[0],first.data.pcm);
    assert.deepEqual([...new Uint8Array(first.data.pcm,0,8)],[0,64,0,128,255,127,0,0]);
    command('ack');
    command('flush');
    const [,tail,done] = processor.messages;
    assert.equal(tail.data.pcm.byteLength,128);
    assert.equal(tail.data.startFrame,320);
    assert.equal(done.data.type,'flushed');
    feed([left,right]);
    command('flush');
    assert.equal(processor.messages.length,3);
});

test('worklet caps unacknowledged chunks and does not fabricate a flush acknowledgement after overflow', () => {
    const {processor,feed,command} = worklet();
    const block = new Float32Array(1600);
    for (let index = 0; index < 10; index++) feed([block]);
    command('flush');
    const messages = processor.messages.map(({data}) => data.type);
    assert.deepEqual(messages,[...Array(8).fill('pcm'),'overflow']);
});

test('a late final is suppressed even before the permission change event is dispatched', async () => {
    const local = fixture();
    local.speech.start();
    const socket = await local.ready();
    local.permission.state = 'denied';
    socket.receive(message('final',0));
    local.permission.fire('change');
    assert.equal(local.results().length,0);
    assert.deepEqual(local.types(),['audiostart','audioend','error','end']);
    assert.equal(local.events.at(-2).reason,'permission-revoked');
});

test('socket loss ends active capture and an explicit restart ignores all callbacks from the prior session', async () => {
    const streams = [microphone(),microphone()];
    let opened = 0;
    const local = fixture({getMedia:() => Promise.resolve(streams[opened++])});
    local.speech.start();
    const first = await local.ready('first-session');
    const oldReceive = first.onmessage;
    const oldClose = first.onclose;
    const oldAudio = local.nodes[0].port.onmessage;
    local.nodes[0].send(pcm([17]));
    oldClose();
    assert.equal(streams[0].track.stops,1);
    assert.equal(local.contexts[0].closes,1);
    assert.equal(first.closes,1);
    assert.equal(local.events.at(-2).reason,'socket-closed');
    await settle();
    assert.equal(local.sockets.length,1);
    assert.equal(opened,1);
    assert.equal(local.timers.size,0);

    local.speech.start();
    const second = await local.ready('second-session');
    oldReceive({data:JSON.stringify(message('final',50,{session:'first-session'}))});
    oldClose();
    oldAudio({data:pcm([40])});
    second.receive(message('final',51,{session:'first-session'}));
    assert.equal(local.results().length,0);
    assert.equal(first.writes.length,1);
    assert.deepEqual(second.writes,[]);
    assert.equal(streams[1].track.stops,0);

    local.nodes[1].send(pcm([23]));
    assert.equal(new DataView(second.writes[0]).getUint32(0,true),1);
    second.receive(message('final',1,{session:'second-session'}));
    assert.equal(local.results().length,1);
    assert.equal(local.results()[0].session,'second-session');
    assert.equal(streams[1].track.stops,1);
    assert.equal(second.closes,1);
});
