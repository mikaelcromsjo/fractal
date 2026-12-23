// Real-time talking avatar in the browser — the live counterpart of render.py.
//
// render.py makes a film: every frame is composited and warped in Python, about 70 seconds of work
// for 10 seconds of video, so it can never follow a voice that is being spoken now. This player
// draws the same avatar from a small pack of images (export_web.py): the still face, the mouth
// shapes cut to the mouth polygon, and the eyes closed, half closed and glancing aside. Each frame
// it picks the mouth that matches how loud the voice is at this instant and moves the head a
// little, which costs a few drawImage calls and runs at the screen's own rate.
//
//   const avatar = await SpeakAvatar.load('/avatar/puppet');   // the folder export_web.py wrote
//   function frame(ms) { avatar.draw(ctx, level(), ms); requestAnimationFrame(frame); }
//
// `level` is 0..1, how loud the voice is right now (an AnalyserNode's RMS, say). Pass 0 when
// nothing is being said and the mouth closes by itself; blinks and glances keep going.
//
// A fourth argument sets the mood: 'smile' (a closed smile while quiet) or 'think' (he looks at you,
// and up for a moment now and then), 'pray' (the hands come together at the chest; he can
// talk meanwhile) or 'bow' (the same hands, and the head bows), 'wave', 'point', 'open' or 'feel' (a hand
// gesture, talking or quiet) or 'laugh' (the mouth, when nothing is said), or any fill or dance move in
// gestures.json ('drum', 'disco' ...). Without it, or in a pack
// without those images, the face is neutral. A voice always wins: the smile and the head poses make way
// before the mouth opens. A fifth argument, 0..1, says how round the sound is right now: an "oo"
// gets the round mouth.
//
// What the film has and this does not: the turned head (render.py warps the face pixel by pixel)
// and the head-only fade, so here the whole picture moves instead — a smaller movement, no seam.
(function (global) {
  const FPS = 25; // the rate render.py's constants were tuned at; everything below is scaled to it
  const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
  const between = (a, b) => a + Math.random() * (b - a);

  // render.follow(): rises with `up`, falls with `down`, per 1/FPS second.
  const follow = (v, target, up, down, step) => {
    const k = 1 - (1 - (target > v ? up : down)) ** step;
    return v + (target - v) * k;
  };

  // render.wander(): smooth random movement in -1..1, a new key every `every` seconds.
  class Wander {
    constructor(every) {
      this.every = every;
      this.t = 0;
      this.from = Math.random() * 2 - 1;
      this.to = Math.random() * 2 - 1;
    }

    value(dt) {
      this.t += dt;
      while (this.t >= this.every) {
        this.t -= this.every;
        this.from = this.to;
        this.to = Math.random() * 2 - 1;
      }
      const f = this.t / this.every;
      return this.from + (this.to - this.from) * f * f * (3 - 2 * f); // smoothstep
    }
  }

  // Where gesture `g` has moved a hand at `t` seconds: degrees inwards, pixels aside and down (of 1024).
  // The same sums as puppetlib.py's hand_motion() and body_motion().
  const motion = (g, t, right) => {
    const phase = 2 * Math.PI * ((g.rate || 0) * t - (right ? g.offset || 0 : 0));
    const s = Math.sin(phase);
    return [(g.lean || 0) - s * (g.swing || 0), s * (g.slide || 0), (0.5 - 0.5 * Math.cos(phase)) * (g.dip || 0)];
  };
  const bodyMotion = (g, t) => {
    const b = g.body || {};
    const s = Math.sin(2 * Math.PI * (b.rate || 0) * t);
    return [s * (b.sway || 0), s * (b.tilt || 0), Math.abs(s) * (b.bounce || 0)];
  };

  class Avatar {
    constructor(manifest, images) {
      this.m = manifest;
      this.gestures = manifest.gestures || {}; // gestures.json: hands, swing, seconds in and out
      this.bowSink = manifest.bowSink || 0; // how far the folded hands go down in a bow, at 1024 px
      this.img = images;
      this.size = manifest.size;
      this.pivot = manifest.pivot || [manifest.size / 2, manifest.size * 0.8];
      this.mouthLevels = manifest.mouth.frames.map((f) => f.level);
      this.gazeLevels = (manifest.eyes.gaze || []).map((f) => f.level);
      this.opening = 0;
      this.nod = 0;
      this.gaze = 0;
      this.gazeTarget = 0;
      this.rightLevels = (manifest.eyes.gazeRight || []).map((f) => f.level);
      this.toRight = false;
      this.smile = 0;
      this.pose = 0; // 0 front .. 1 all the way into `poseName`
      this.poseName = 'up';
      this.hands = {}; // per hand: 0 below the edge .. 1 all the way up
      this.switching = manifest.switch || { fall: 0.28, pause: 0.12 };
      this.handsFree = 0; // when the hands of the next gesture may come: the old ones are gone by then
      this.raisedBy = {}; // per hand: the gesture that raised it last
      this.within = {}; // per gesture: 0 out of it .. 1 all in; moves blend by it, so one flows into the next
      this.laugh = 0;
      this.round = 0;
      this.poseUp = true; // while thinking: up, or looking back for a moment
      this.poseUntil = 0;
      this.mood = '';
      this.tiltW = new Wander(45 / FPS);
      this.swayW = new Wander(35 / FPS);
      this.tilt = 0;
      this.sway = 0;
      this.last = 0;
      this.clock = 0;
      this.blinkAt = between(1, 2.5);
      this.blink = 0; // 0 open · 1 half · 2 closed
      this.blinkUntil = 0;
      this.lookAt = between(1.5, 3.5);
      this.lookUntil = 0;
    }

    // Nearest frame by level, the way render.py picks one.
    nearest(levels, v) {
      let best = 0;
      for (let i = 1; i < levels.length; i++) {
        if (Math.abs(levels[i] - v) < Math.abs(levels[best] - v)) best = i;
      }
      return best;
    }

    advance(dt) {
      const step = dt * FPS; // in render.py's frames
      this.clock += dt;
      this.tilt = this.tiltW.value(dt) * (1.3 * Math.PI) / 180; // render.py: ±1.3°
      this.sway = this.swayW.value(dt) * 5; // ±5 px at 1024
      this.moods(dt);
      const free = this.pose > 0 || this.smile > 0.3 ? 0 : 1; // the mouth waits for a neutral face
      this.opening = follow(this.opening, clamp(this.level, 0, 1) * free, 0.75, 0.5, step);
      this.nod = follow(this.nod, clamp(this.level, 0, 1), 0.3, 0.12, step);

      // blinks: half, closed, closed, half — four frames, as in render.blinks()
      if (this.clock >= this.blinkAt && !this.pose) {
        this.blink = 1;
        this.blinkUntil = this.clock + 4 / FPS;
        this.blinkAt = this.clock + between(2, 5);
      }
      if (this.blinkUntil) {
        const gone = (this.blinkUntil - this.clock) * FPS; // 4 → 0
        this.blink = gone > 3 || gone < 1 ? 1 : 2;
        if (gone <= 0) { this.blink = 0; this.blinkUntil = 0; }
      }

      // glances aside, eased: eyes move fast, settle slower (render.looks())
      if (this.gazeLevels.length) {
        if (this.clock >= this.lookAt && !this.lookUntil && !this.still() && !this.pose) {
          if (this.gaze < 0.02) this.toRight = this.rightLevels.length > 0 && Math.random() < 0.5;
          this.gazeTarget = this.gazeLevels[this.gazeLevels.length - 1];
          this.lookUntil = this.clock + between(1, 2.2);
        }
        if (this.lookUntil && (this.clock >= this.lookUntil || this.still())) {
          this.gazeTarget = 0;
          this.lookUntil = 0;
          this.lookAt = this.clock + between(3, 6);
        }
        const s = (Math.min(this.gaze, this.gazeTarget) < 0.5 ? 0.17 : 0.09) * step;
        this.gaze += clamp(this.gazeTarget - this.gaze, -s, s);
      }
    }

    // Moods with a head pose of their own want the eyes back in the middle first.
    still() { return this.mood === 'think' || this.mood === 'bow'; }

    // The smile, the hands and the head poses, eased towards what the mood asks for.
    moods(dt) {
      const quiet = this.level < 0.02 && this.opening < 0.06;
      const gesture = this.gestures[this.mood];
      const smiling = (this.mood === 'smile' || (gesture && gesture.smiles)) && quiet && !this.pose && this.img.smile.length;
      this.smile = clamp(this.smile + (smiling ? dt / ((this.gestures.smile || {}).rise || 0.35) : -dt / 0.12), 0, 1); // out fast: a voice wins

      for (const [name, g] of Object.entries(this.gestures)) {
        const v = (this.within[name] || 0) + (name === this.mood ? dt / (g.rise || 0.55) : -dt / (g.fall || 0.45));
        this.within[name] = clamp(v, 0, 1);
      }
      // never two pairs: other hands leave first, and quickly, then a short pause, then the new ones come
      const wanted = (gesture && gesture.hands) || [];
      if (Object.keys(this.hands).some((h) => this.hands[h] > 0 && !wanted.includes(h))) this.handsFree = this.clock + this.switching.pause;
      const wait = this.clock < this.handsFree;
      for (const hand of Object.keys(this.img.hands)) {
        const raise = wanted.includes(hand) && (!wait || this.hands[hand] > 0);
        if (raise) this.raisedBy[hand] = gesture;
        // the folded hands keep pray's pace in a bow too, as in render.py; others leave at the pace they came
        const { rise = 0.55, fall = 0.45 } = (hand === 'pray' && this.gestures.pray) || this.raisedBy[hand] || {};
        this.hands[hand] = clamp((this.hands[hand] || 0) + (raise ? dt / rise : -dt / (wanted.length ? Math.min(fall, this.switching.fall) : fall)), 0, 1);
      }
      const laughing = this.mood === 'laugh' && this.level < 0.02 && this.smile < 0.3 && !this.pose && this.img.laugh;
      const laugh = this.gestures.laugh || {};
      this.laugh = clamp(this.laugh + (laughing ? dt / (laugh.rise || 0.25) : -dt / (laugh.fall || 0.2)), 0, 1);
      this.round = clamp(this.round + (this.roundness > 0.5 && this.level > 0.05 ? dt / 0.07 : -dt / 0.09), 0, 1);

      const { up: upFor = [0.9, 1.5], front: frontFor = [2.6, 4.2] } = this.gestures.think || {}; // mostly he looks at you
      const thinking = this.mood === 'think' && !!this.img.poses.up;
      const bowing = this.mood === 'bow' && !!this.img.poses.bow;
      if (!thinking) {
        this.poseUp = true;
        this.poseUntil = 0;
      } else if (!this.poseUntil) {
        this.poseUntil = this.clock + between(...upFor);
      } else if (this.clock >= this.poseUntil) {
        this.poseUp = !this.poseUp;
        this.poseUntil = this.clock + between(...(this.poseUp ? upFor : frontFor));
        if (!this.poseUp) this.blinkAt = this.clock + 0.55; // blink once he is back in front
      }
      // the pose is a whole picture, so it starts only from the plain face: nothing jumps
      const plain = quiet && !this.laugh && this.gaze < 0.02 && this.smile < 0.05 && !this.blink;
      const want = bowing ? 'bow' : thinking && this.poseUp ? 'up' : '';
      if (want && !this.pose && plain) this.poseName = want; // one pose ends before the next begins
      const into = want && want === this.poseName && (this.pose > 0 || plain);
      const slow = (this.gestures[this.poseName === 'bow' ? 'bow' : 'think'] || {}).rise || 0.45; // a bow takes its time
      const rush = this.level > 0.02 ? 0.16 : slow; // seconds to come back: quick if he has to speak
      this.pose = clamp(this.pose + (into ? dt / slow : -dt / rush), 0, 1);
    }

    // Every gesture he is in, with how far (eased).
    active() {
      return Object.keys(this.gestures).filter((n) => this.within[n] > 0)
        .map((n) => [this.gestures[n], this.within[n] ** 2 * (3 - 2 * this.within[n])]);
    }

    // Draw one frame, fitted to the canvas and centred. `level` is 0..1 right now, `now` is
    // a timestamp in ms (requestAnimationFrame's), `mood` as at the top.
    draw(ctx, level, now, mood, round) {
      this.roundness = round || 0;
      this.level = level || 0;
      this.mood = mood || '';
      const dt = this.last ? Math.min((now - this.last) / 1000, 0.1) : 1 / 60;
      this.last = now;
      this.advance(dt);

      const { width: W, height: H } = ctx.canvas;
      const fit = Math.min(W, H) / this.size;
      const unit = this.size / 1024; // render.py's pixels, in this pack's scale
      const body = [0, 0, 0]; // aside, degrees, up: he dances along
      for (const [g, k] of this.active()) bodyMotion(g, this.clock).forEach((v, i) => { body[i] += v * k; });
      const sway = (this.sway + body[0]) * unit;
      const breath = Math.sin(this.clock * 2 * Math.PI * 0.25) * 1.5 * unit;
      const giggle = this.laugh * Math.abs(Math.sin(this.clock * Math.PI * 4.5)) * 9; // shakes with it
      const lift = breath - (this.nod * 9 + giggle + body[2]) * unit;

      ctx.clearRect(0, 0, W, H);
      ctx.save();
      ctx.translate((W - this.size * fit) / 2, (H - this.size * fit) / 2);
      ctx.scale(fit, fit);
      ctx.translate(this.pivot[0] + sway, this.pivot[1] + lift);
      ctx.rotate(this.tilt + (body[1] * Math.PI) / 180);
      ctx.scale(1, 1 + 0.008 * this.opening); // the face stretches a little as the mouth opens
      ctx.translate(-this.pivot[0], -this.pivot[1]);

      const { smile, poses } = this.img;
      const up = poses[this.poseName] || [];
      const eased = this.pose * this.pose * (3 - 2 * this.pose);
      const raised = up.length ? Math.round(eased * up.length) : 0;
      if (raised) { // the whole head has moved: one picture, with its own eyes and closed mouth
        ctx.drawImage(up[raised - 1], 0, 0);
        this.drawHands(ctx);
        ctx.restore();
        return;
      }
      ctx.drawImage(this.img.base, 0, 0);
      const smiling = smile.length ? Math.round(this.smile * smile.length) : 0;
      const { oo } = this.img;
      const rounded = this.opening > 0.08 ? Math.round(this.round * oo.length) : 0;
      let mouth;
      if (smiling) mouth = smile[smiling - 1];
      else if (this.laugh > 0.8) mouth = this.img.laugh;
      else if (rounded) mouth = oo[rounded - 1];
      else mouth = this.img.mouth[this.nearest(this.mouthLevels, Math.max(this.opening, this.laugh))];
      const [mx, my] = this.m.mouth.box;
      ctx.drawImage(mouth, mx, my);
      const [ex, ey] = this.m.eyes.box;
      if (this.gaze > 0.02 && this.img.gaze.length) {
        const [side, levels] = this.toRight ? [this.img.right, this.rightLevels] : [this.img.gaze, this.gazeLevels];
        ctx.drawImage(side[this.nearest(levels, this.gaze)], ex, ey);
      }
      if (this.blink) ctx.drawImage(this.blink === 2 ? this.img.closed : this.img.half, ex, ey);
      this.drawHands(ctx);
      ctx.restore();
    }

    // The hands rise from below the picture's edge and are cut off at it, like the shirt.
    drawHands(ctx) {
      const raised = Object.keys(this.img.hands).filter((h) => this.hands[h] > 0);
      if (!raised.length) return;
      ctx.beginPath();
      ctx.rect(-this.size, -this.size, this.size * 3, this.size * 2);
      ctx.clip();
      for (const hand of raised) {
        const { at: [x, y], pivot: [px, py] } = this.m.hands[hand];
        const up = this.hands[hand];
        const eased = up * up * (3 - 2 * up);
        const right = hand.endsWith('-right');
        const unit = this.size / 1024;
        const by = [0, 0, 0]; // degrees inwards, aside, down
        for (const [g, k] of this.active()) {
          if ((g.hands || []).includes(hand)) motion(g, this.clock, right).forEach((v, i) => { by[i] += v * k; });
        }
        // folded hands sink with the bowing head, or they would cover the mouth
        const sink = hand === 'pray' && this.poseName === 'bow' ? this.pose * this.pose * (3 - 2 * this.pose) * this.bowSink * (this.size / 1024) : 0;
        ctx.save();
        ctx.translate(px + by[1] * unit, py + by[2] * unit + sink + (1 - eased) * (this.size - y));
        ctx.rotate(((right ? by[0] : -by[0]) * Math.PI) / 180); // two hands move as mirror images
        ctx.drawImage(this.img.hands[hand], x - px, y - py);
        ctx.restore();
      }
    }
  }

  const picture = (url) => new Promise((ok, no) => {
    const im = new Image();
    im.onload = () => ok(im);
    im.onerror = () => no(new Error(`avatar: ${url} did not load`));
    im.src = url;
  });

  // load('/avatar/puppet') — the folder export_web.py wrote, with avatar.web.json in it.
  async function load(base) {
    const dir = base.replace(/\/$/, '');
    const m = await fetch(`${dir}/avatar.web.json`).then((r) => {
      if (!r.ok) throw new Error(`avatar: no pack at ${dir}`);
      return r.json();
    });
    const at = (f) => picture(`${dir}/${f}`);
    const [baseImg, mouth, gaze, right, smile, closed, half] = await Promise.all([
      at(m.base),
      Promise.all(m.mouth.frames.map((f) => at(f.file))),
      Promise.all((m.eyes.gaze || []).map((f) => at(f.file))),
      Promise.all((m.eyes.gazeRight || []).map((f) => at(f.file))),
      Promise.all((m.smile || []).map(at)),
      at(m.eyes.closed),
      at(m.eyes.half),
    ]);
    const img = { base: baseImg, mouth, gaze, right, smile, closed, half, poses: {}, hands: {}, oo: [], laugh: null };
    // the poses are half the pack: the face shows without them and gets them when they are here
    (async () => {
      for (const [name, h] of Object.entries(m.hands || {})) img.hands[name] = await at(h.file);
      img.oo = await Promise.all((m.oo || []).map(at));
      if (m.laugh) img.laugh = await at(m.laugh);
      for (const [name, files] of Object.entries(m.poses || {})) img.poses[name] = await Promise.all(files.map(at));
    })().catch(() => {});
    return new Avatar(m, img);
  }

  global.SpeakAvatar = { load };
}(typeof window !== 'undefined' ? window : globalThis));
