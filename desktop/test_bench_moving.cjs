const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname,'bench.js'),'utf8');
const draw = source.slice(source.indexOf('let animation;'),source.indexOf('function drawCanvas('));

function scene(radius,seed,width=1220,height=506) {
    let advance,press;
    const circles = [];
    const result = {attempts:[],order:[],misses:0,ok:null};
    const context = {
        clearRect() { circles.length = 0; },
        arc(x,y,r) { if (r===radius) circles.push({x,y}); },
        scale() {},beginPath() {},fill() {},fillText() {},moveTo() {},lineTo() {},stroke() {}
    };
    const canvas = {
        style:{},getContext:()=>context,
        getBoundingClientRect:()=>({left:0,top:0,width,height}),
        addEventListener(type,listener) { if (type==='pointerdown') press = listener; }
    };
    const math = Object.create(Math);
    math.random = () => (seed=(1664525*seed+1013904223)>>>0)/2**32;
    vm.runInNewContext(draw+'\ndrawMoving()',{
        Math:math,width,height,window:{devicePixelRatio:1},document:{createElement:()=>canvas,getElementById:()=>({})},
        radiusPicker:{value:String(radius)},countPicker:{value:'12'},field:{append() {}},log:{},result,
        crypto:{randomUUID:()=>String(seed)},performance:{now:()=>0},now:()=>0,status() {},report() {},
        clamp:(v,lo,hi)=>Math.min(hi,Math.max(lo,v)),requestAnimationFrame:callback=>{advance=callback;}
    });
    return {
        circles,advance:time=>advance(time),
        click(clientX,clientY) {
            press({isTrusted:true,isPrimary:true,button:0,clientX,clientY});
            return result.attempts.at(-1);
        }
    };
}

test('moving target scores the visible circle after repeated collisions',()=>{
    const field = scene(66,107);
    for (let frame=1;frame<=510;frame++) field.advance(frame*1000/60);
    const top = field.circles.findLastIndex(({x,y})=>Math.hypot(x-985,y-267)<=66);
    assert.equal(field.click(985,267).button,top<0 ? null : top+1);
    assert.equal(field.circles.length,12);
    for (const [i,a] of field.circles.entries()) {
        for (const b of field.circles.slice(i+1)) assert.ok(Math.hypot(a.x-b.x,a.y-b.y)>=132);
    }
});

test('moving target uses the drawn radius and excludes the trail',()=>{
    for (const radius of [28,36,66]) {
        const field = scene(radius,101);
        const first = field.circles[0];
        assert.equal(field.click(first.x+radius-.1,first.y).button,1);
        const second = field.circles[1];
        assert.equal(field.click(second.x+radius+.1,second.y).button,null);
    }
});
