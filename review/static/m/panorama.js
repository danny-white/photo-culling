/* The full preview stays behind the detail tiles, so drags never expose an empty crop.
   Positions, seams and the locator are all in the original DNG coordinate system. */
window.panoViewer = function (box, info, focus, preview, getCrop, keepCrops) {
  const {width: W, height: H, seams, revision} = info;
  const plane = box.querySelector('.pano-plane'), locator = document.querySelector('.pano-locator');
  const controls = document.querySelector('.pano-tools'), status = document.querySelector('.pano-status');
  const overlay = plane.querySelector('svg'), dpr = Math.min(devicePixelRatio || 1, 3);
  const images = new Map();
  let x = focus.u * W, y = focus.v * H, z = 1 / dpr, left, top, fit, pending, seam = -1;
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
  plane.querySelector('img').src = locator.querySelector('img').src = preview;
  plane.querySelector('img').onerror = () => { status.textContent = 'Preview unavailable'; };
  overlay.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
  for (const line of seams) {
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
    path.setAttribute('points', line.map(([u,v]) => [u*W,v*H].join(',')).join(' '));
    overlay.append(path);
  }

  function tiles() {
    if (!box.isConnected) return;
    const needed = new Map();
    if (z * dpr >= .5 && z > fit * 1.01) {
      // Equal divisions avoid tiny edge tiles and clamped centres at the far side.
      const cols = Math.ceil(W / 1280), rows = Math.ceil(H / 1280);
      for (let j = 0; j < rows; j++) for (let i = 0; i < cols; i++) {
        const l = Math.round(i*W/cols), t = Math.round(j*H/rows);
        const w = Math.round((i+1)*W/cols)-l, h = Math.round((j+1)*H/rows)-t;
        if (l+w <= left || t+h <= top || l >= left+box.clientWidth/z || t >= top+box.clientHeight/z) continue;
        const url = '/m/api/crop/' + focus.id + '?x=' + ((l+w/2+.01)/W) + '&y=' + ((t+h/2+.01)/H) +
          '&w=' + w + '&h=' + h + '&pano=' + encodeURIComponent(revision);
        needed.set(url, {l,t,w,h});
      }
    }
    keepCrops([...needed.keys()]);
    for (const [url, im] of images) if (!needed.has(url)) { im.remove(); images.delete(url); }
    function update() {
      const values = [...images.values()];
      status.textContent = values.some(im => im.dataset.error) ? 'Merged preview · full resolution unavailable' :
        values.some(im => !im.naturalWidth) ? 'Loading detail…' :
        values.length ? Math.round(z*dpr*100) + '% · Drag to pan' : 'Preview · Tap to inspect';
    }
    for (const [url, r] of needed) {
      if (images.has(url)) continue;
      const im = new Image();
      images.set(url, im);
      Object.assign(im.style, {left:r.l+'px',top:r.t+'px',width:r.w+'px',height:r.h+'px'});
      const failed = () => { im.dataset.error = '1'; update(); };
      im.onload = () => { if (images.get(url) === im) plane.insertBefore(im, overlay); update(); };
      im.onerror = failed;
      getCrop(url).then(src => { im.src = src; }).catch(failed);
    }
    update();
  }
  function paint() {
    const w = box.clientWidth, h = box.clientHeight;
    fit = Math.min(w/W,h/H);
    z = clamp(z,fit,Math.max(fit,4/dpr));
    const dx = w/z/2, dy = h/z/2;
    x = dx >= W/2 ? W/2 : clamp(x,dx,W-dx);
    y = dy >= H/2 ? H/2 : clamp(y,dy,H-dy);
    left = x-dx; top = y-dy;
    Object.assign(plane.style, {width:W+'px',height:H+'px',
      transform:'translate('+(-left*z)+'px,'+(-top*z)+'px) scale('+z+')'});
    Object.assign(locator.querySelector('span').style, {
      left:Math.max(0,left/W*100)+'%', top:Math.max(0,top/H*100)+'%',
      width:Math.min(100,dx*200/W)+'%', height:Math.min(100,dy*200/H)+'%'});
    clearTimeout(pending);
    pending = setTimeout(tiles,80);
  }
  function zoom(next, px, py) {
    const r = box.getBoundingClientRect();
    const scale = clamp(next, fit, Math.max(fit,4/dpr));
    x += (px-r.left-r.width/2)*(1/z-1/scale);
    y += (py-r.top-r.height/2)*(1/z-1/scale);
    z = scale; paint();
  }
  box.onwheel = e => { e.preventDefault(); zoom(z*Math.exp(-e.deltaY*.002),e.clientX,e.clientY); };
  let drag;
  box.onpointerdown = e => {
    if (e.button !== 0 || !e.isPrimary) return;
    box.setPointerCapture(e.pointerId);
    drag = {px:e.clientX,py:e.clientY,x,y};
  };
  box.onpointermove = e => {
    if (!drag || !e.isPrimary) return;
    x = drag.x-(e.clientX-drag.px)/z; y = drag.y-(e.clientY-drag.py)/z;
    paint();
  };
  box.onpointerup = e => {
    if (!drag || !e.isPrimary) return;
    if (Math.hypot(e.clientX-drag.px,e.clientY-drag.py)<5)
      zoom(z*dpr < .95 ? 1/dpr : fit,e.clientX,e.clientY);
    drag = null;
  };
  box.onpointercancel = () => { drag = null; };
  locator.onclick = e => {
    const r = locator.getBoundingClientRect();
    x = e.detail ? W*(e.clientX-r.left)/r.width : W/2;
    y = e.detail ? H*(e.clientY-r.top)/r.height : H/2;
    z = Math.max(z,1/dpr); paint();
  };
  controls.onclick = e => {
    const action = e.target.dataset.tool;
    if (action === 'fit') z = fit;
    if (action === 'actual') z = 1/dpr;
    if (action === 'seams') {
      const on = overlay.classList.toggle('visible');
      e.target.setAttribute('aria-pressed',on);
    }
    if (action === 'next') {
      seam = (seam+1)%seams.length;
      const [u,v] = seams[seam].reduce((a,b) => Math.abs(a[1]-.5)<Math.abs(b[1]-.5)?a:b);
      x = u*W; y = v*H; z = 1/dpr;
      overlay.classList.add('visible');
      const seamBtn = controls.querySelector('[data-tool="seams"]');
      if (seamBtn) seamBtn.setAttribute('aria-pressed', 'true');
      e.target.textContent = 'Seam '+(seam+1)+' / '+seams.length+' ›';
    }
    paint();
  };
  const resize = new ResizeObserver(paint);
  resize.observe(box);
  paint();
  return () => { resize.disconnect(); clearTimeout(pending); keepCrops([]); };
};
