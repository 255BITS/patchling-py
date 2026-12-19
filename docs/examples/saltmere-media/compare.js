// Both renders are in a single movie. Always copy the same rectangle from
// the top (before) and bottom (after) half of the same decoded frame.
const beats = {
  release: [26, 'Beside Odo’s face', 'Above his staff'],
  flight:  [34, 'One solid tail', 'Sparks split away'],
  impact:  [49, 'A short burst', 'Embers fall farther'],
};

// Left and top of a 256 × 144 window in the original 1152 × 512 battle.
// Track the shot once. Never center the two fireballs independently.
const path = [
  [19, 200, 230], [26, 210, 254], [29, 276, 230], [34, 364, 176],
  [38, 484, 142], [42, 610, 110], [45, 726, 76], [49, 726, 76],
];
function crop(frame) {
  const end = path.findIndex(row => row[0] >= frame);
  if (end <= 0) return path[end === 0 ? 0 : path.length - 1].slice(1);
  const [a, x, y] = path[end - 1];
  const [b, u, v] = path[end];
  const t = (frame - a) / (b - a);
  return [x + t * (u - x), y + t * (v - y)];
}

function compare(root) {
  const movie = root.querySelector('video');
  const slider = root.querySelector('input');
  const play = root.querySelector('#motion');
  const scale = root.querySelector('.sal-scale');
  const tabs = root.querySelectorAll('[data-pose]');
  const panes = [...root.querySelectorAll('.sal-pane')];
  const views = panes.map(pane => pane.querySelector('canvas').getContext('2d'));
  const status = root.querySelector('.sal-readout');
  const first = Number(slider.min), last = Number(slider.max);
  let frame = Number(slider.value), wide = false, playing = false, includeWindup = true;
  let token = 0, raf = 0, drawn = -1;
  const fps = 15;
  if ((movie.hasAttribute('data-webm') || document.documentElement.hasAttribute('data-webm')) &&
      !movie.canPlayType('video/mp4; codecs="avc1.640028"') && movie.canPlayType('video/webm; codecs="vp9"')) {
    movie.dataset.src = movie.dataset.src.replace(/\.mp4$/, '.webm');
  }

  function describe(n) {
    frame = n;
    slider.value = n;
    const phase = n < 28 ? 'release' : n < 45 ? 'flight' : 'impact';
    const windup = n < beats.release[0];
    const [key, left, right] = windup ? [null, 'A faint glow', 'A brighter glow'] : beats[phase];
    slider.setAttribute('aria-valuetext', phase + ', frame ' + (n - first + 1) + ' of ' + (last - first + 1));
    if (root.dataset.beat !== phase || root.hasAttribute('data-windup') !== windup) {
      root.dataset.beat = phase;
      root.toggleAttribute('data-windup', windup);
      panes.forEach((pane, i) => {
        const label = i ? right : left;
        pane.querySelector('.sal-heading span').textContent = label;
        pane.querySelector('.sal-crop').setAttribute('aria-label', (i ? 'After, ' : 'Before, ') + label);
      });
      tabs.forEach(tab => tab.setAttribute('aria-pressed', String(tab.dataset.pose === phase)));
    }
    return n === key;
  }

  function draw() {
    if (movie.readyState < 2 || movie.seeking || !movie.videoWidth) return;
    const n = Math.max(first, Math.min(last, Math.floor(movie.currentTime * fps + .001)));
    if (playing && n >= last) return freeze(last);
    if (n === drawn || (!playing && n !== frame)) return;
    drawn = n;
    if (describe(n) && !playing && !wide) {
      root.removeAttribute('data-live');
      return;
    }
    const width = movie.videoWidth, height = movie.videoHeight / 2;
    const [x, y] = crop(n);
    views.forEach((ctx, i) => {
      const rect = wide ? [0, 0, width, height] : [width * x / 1152, height * y / 512, width * 256 / 1152, height * 144 / 512];
      const w = wide ? width : 512, h = wide ? height : 288;
      if (ctx.canvas.width !== w) { ctx.canvas.width = w; ctx.canvas.height = h; }
      ctx.drawImage(movie, rect[0], rect[1] + i * height, rect[2], rect[3], 0, 0, w, h);
    });
    root.setAttribute('data-live', '');
  }

  function tick() {
    draw();
    if (playing) raf = requestAnimationFrame(tick);
  }

  function stop() {
    token++;
    playing = false;
    cancelAnimationFrame(raf);
    raf = 0;
    movie.pause();
    root.removeAttribute('data-playing');
    play.querySelector('span').textContent = frame === last ? 'Replay' : 'Play both';
  }

  function seek() {
    drawn = -1;
    // Seek inside the frame, away from the decoder's boundary rounding.
    movie.currentTime = (frame + .25) / fps;
  }

  function freeze(n) {
    const keyframe = describe(n);
    stop();
    status.textContent = '';
    if (keyframe && !wide) {
      root.removeAttribute('data-live');
    } else if (movie.readyState >= 1 && !movie.error) {
      seek();
    } else if (movie.networkState !== movie.NETWORK_LOADING) {
      if (!movie.hasAttribute('src')) movie.src = movie.dataset.src;
      movie.load();
    }
  }

  function setView(full) {
    wide = full;
    root.toggleAttribute('data-wide', wide);
    scale.title = wide ? 'Show the close-up' : 'Show the full battlefield';
    scale.querySelector('span').textContent = wide ? 'Close-up' : 'Full view';
    drawn = -1;
  }

  function unavailable() {
    setView(false);
    freeze(beats[root.dataset.beat][0]);
    status.textContent = 'Video unavailable. Choose Release, Flight or Impact to compare the stills.';
  }

  async function run() {
    if (playing) return stop();
    const request = ++token;
    if (frame === last || includeWindup) frame = first;
    includeWindup = false;
    status.textContent = '';
    playing = true;
    root.setAttribute('data-playing', '');
    play.querySelector('span').textContent = 'Pause';
    if (!movie.hasAttribute('src')) movie.src = movie.dataset.src;
    for (const wait of [350, 1200, 0]) {
      try {
        if (movie.error) movie.load();
        else if (movie.readyState) seek();
        movie.playbackRate = .5; // The paired film is already at half speed.
        await movie.play();
        if (token === request) tick();
        return;
      } catch (error) {
        if (request !== token) return;
        if (!wait || error.name === 'NotAllowedError') break;
        await new Promise(resolve => setTimeout(resolve, wait));
        if (request !== token) return;
        movie.load();
      }
    }
    unavailable();
  }

  tabs.forEach(tab => tab.addEventListener('click', () => {
    includeWindup = tab.dataset.pose === 'release';
    freeze(beats[tab.dataset.pose][0]);
  }));
  slider.addEventListener('input', () => {
    includeWindup = false;
    freeze(Number(slider.value));
  });
  scale.addEventListener('click', () => {
    setView(!wide);
    if (!playing) freeze(frame);
  });
  play.addEventListener('click', run);
  movie.addEventListener('error', () => {
    // play() retries startup. A failed seek or interrupted stream needs a still.
    if (!playing || raf) unavailable();
  });
  movie.addEventListener('loadedmetadata', seek);
  movie.addEventListener('seeked', draw);
  // Firefox may finish a seek while videoWidth is still zero.
  movie.addEventListener('canplay', draw);
  movie.addEventListener('pause', () => { if (playing && movie.paused && !movie.error) stop(); });
  new IntersectionObserver(([entry]) => { if (!entry.isIntersecting && playing) stop(); }).observe(root);
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
  root.querySelector('.sal-controls').hidden = root.querySelector('.sal-player').hidden = false;
  describe(frame);
}
document.querySelectorAll('[data-compare]').forEach(compare);
