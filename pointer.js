(() => {
    if (window !== window.top) return;
    let active;
    document.addEventListener('pointerdown', event => {
        if (!event.isTrusted || event.button !== 0 || !document.documentElement) return;
        active?.remove();
        const pointer = document.createElement('span');
        pointer.setAttribute('aria-hidden', 'true');
        pointer.textContent = '➤';
        Object.assign(pointer.style, {
            all:'initial', position:'fixed', zIndex:'2147483647', pointerEvents:'none',
            left:`${event.clientX - 29}px`, top:`${event.clientY + 9}px`, color:'#126e55',
            background:'#e9fff4', border:'2px solid #126e55', borderRadius:'12px', padding:'0 5px',
            font:'bold 19px/23px system-ui', transform:'rotate(-35deg)'
        });
        document.documentElement.append(pointer);
        active = pointer;
        setTimeout(() => pointer.remove(), 650);
    }, {capture:true, passive:true});
})();
