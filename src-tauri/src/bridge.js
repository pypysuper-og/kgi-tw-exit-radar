if (window === window.top && window.location.protocol === 'http:' &&
    window.location.hostname === '127.0.0.1') {
  Object.defineProperty(window, 'exitRadarDesktop', {
    value: Object.freeze({
      finish_close: (instanceId, stop) => window.__TAURI__.core.invoke('finish_close', {instanceId, stop}),
      save_file: (filename, text) => window.__TAURI__.core.invoke('save_export', {filename, text}),
    }),
  });
}
