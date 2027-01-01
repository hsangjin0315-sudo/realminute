const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('realminuteDesktop', {
  chooseDataDir: () => ipcRenderer.invoke('realminute:choose-data-dir'),
  restart: () => ipcRenderer.invoke('realminute:restart'),
  chooseWikiDir: () => ipcRenderer.invoke('realminute:choose-wiki-dir'),
  chooseSourceDir: () => ipcRenderer.invoke('realminute:choose-source-dir'),
  chooseModelFile: () => ipcRenderer.invoke('realminute:choose-model-file'),
  systemAudio: ipcRenderer.sendSync('realminute:system-audio-status'),
  onReleaseCapture: callback => {
    const listener = () => callback()
    ipcRenderer.on('realminute:release-capture', listener)
    return () => ipcRenderer.removeListener('realminute:release-capture', listener)
  }
})
