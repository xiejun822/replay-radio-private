(async function () {
  const params = new URLSearchParams(location.search);
  const port = Number(params.get('radio'));
  const page = crypto.randomUUID().replaceAll('-', '');
  const alive = () => fetch('/rr/alive', {method:'POST', body:page}).catch(() => {});
  alive();
  setInterval(alive, 20000);
  window.addEventListener('pageshow', alive);
  window.addEventListener('pagehide', () => navigator.sendBeacon('/rr/bye', page));

  // Upstream loads the layout schema and saved draft before binding its controls.
  if (!document.getElementById('flow-background-preview-video')) {
    await new Promise(resolve => {
      const observer = new MutationObserver(() => {
        if (document.getElementById('flow-background-preview-video')) {
          observer.disconnect();
          resolve();
        }
      });
      observer.observe(document.body, {childList:true});
    });
  }
  const close = document.getElementById('shutdown-studio');
  if (Number.isInteger(port) && port > 0 && port <= 65535) {
    const back = document.createElement('a');
    back.className = close.className;
    back.href = 'http://127.0.0.1:' + port + '/';
    back.textContent = '返回 ReplayRadio';
    close.replaceWith(back);
    // 上游在导出期间还会更新这个控件的 disabled 状态。
    back.id = 'shutdown-studio';
  }
  const id = params.get('clip');
  if (!id) return;
  const notice = document.createElement('p');
  notice.setAttribute('role', 'status');
  notice.className = 'field-note';
  document.getElementById('save-state').closest('.section-heading').after(notice);
  async function readPart(url, label, headers, decode) {
    for (let attempt = 1; ; attempt++) {
      let response;
      try {
        response = await fetch(url, {headers, cache:'no-store'});
        if (response.ok) return await decode(response);
      } catch (error) {
        if (attempt >= 3) throw new Error(label + '失败（已尝试 3 次）：' + error.message);
        notice.textContent = label + '中断，正在重试…';
        await new Promise(resolve => setTimeout(resolve, 300 * attempt));
        continue;
      }
      const detail = await response.json().catch(() => ({}));
      throw new Error(label + '失败（HTTP ' + response.status + '）：' + (detail.error || response.statusText));
    }
  }

  async function importClip() {
    notice.textContent = '正在载入录播切片…';
    try {
      const key = encodeURIComponent(id);
      const info = await readPart('/rr/clip/info/' + key, '读取切片信息', {}, response => response.json());
      if (!Number.isSafeInteger(info.size) || info.size <= 0) throw new Error('切片大小无效，请检查已保存的 MP4');
      const parts = [];
      const step = 4 * 1024 * 1024;
      for (let start = 0; start < info.size; start += step) {
        const end = Math.min(start + step, info.size) - 1;
        const label = '读取 MP4 ' + Math.floor(start * 100 / info.size) + '%';
        notice.textContent = label + ' · ' + info.name;
        const part = await readPart('/rr/clip/media/' + key, label, {Range:'bytes=' + start + '-' + end}, async response => {
          const blob = await response.blob();
          if (blob.size !== end - start + 1) throw new Error('收到的视频数据长度与请求不符');
          return blob;
        });
        parts.push(part);
      }
      const files = new DataTransfer();
      files.items.add(new File(parts, info.name, {type:'video/mp4'}));
      const video = document.getElementById('video-source');
      video.preload = 'auto';
      const input = document.getElementById('video-input');
      input.files = files.files;
      input.dispatchEvent(new Event('change', {bubbles:true}));
      if (!video.getAttribute('src')) throw new Error('制作台未接收到视频素材');
      document.getElementById('visual-source-video').click();
      for (const [field, value] of [['song-title', info.song], ['song-artist', info.artist]]) {
        const control = document.getElementById(field);
        if (!control.value && value) {
          control.value = value;
          control.dispatchEvent(new Event('input'));
        }
      }
      if (video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) {
        await new Promise((resolve, reject) => {
          const listeners = new AbortController();
          function finish(error) {
            listeners.abort();
            clearTimeout(timer);
            if (error) reject(error);
            else resolve();
          }
          const timer = setTimeout(() => finish(new Error('视频首帧读取超时')), 60000);
          video.addEventListener('loadeddata', () => finish(), {signal:listeners.signal});
          video.addEventListener('error', () => finish(new Error('浏览器无法解码这段视频')), {signal:listeners.signal});
          if (video.error) finish(new Error('浏览器无法解码这段视频'));
        });
      }
      notice.textContent = '已导入 ' + info.name;
      for (const control of [input, document.getElementById('media-input')]) {
        control.addEventListener('change', () => notice.remove(), {once:true});
      }
    } catch (error) {
      notice.textContent = '切片导入失败：' + error.message + ' ';
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = '重新读取已保存的切片';
      retry.onclick = importClip;
      notice.append(retry);
    }
  }
  await importClip();
})();
