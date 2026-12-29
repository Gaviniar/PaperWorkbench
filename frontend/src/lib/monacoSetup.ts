import * as monaco from 'monaco-editor'
import { loader } from '@monaco-editor/react'
import EditorWorker from 'monaco-editor/editor/editor.worker?worker'

// Configure Monaco Editor strictly from local Vite bundle + Worker (zero cdn.jsdelivr.net requests)
const globalScope = self as unknown as {
  MonacoEnvironment?: {
    getWorker: (_workerId: string, _label: string) => Worker
  }
}

globalScope.MonacoEnvironment = {
  getWorker() {
    return new EditorWorker()
  },
}

if (!monaco.languages.getLanguages().some((lang) => lang.id === 'latex')) {
  monaco.languages.register({ id: 'latex', extensions: ['.tex', '.sty', '.cls', '.bib'] })
  monaco.languages.setMonarchTokensProvider('latex', {
    tokenizer: {
      root: [
        [/%.*$/, 'comment'],
        [/\\[a-zA-Z@]+\*?/, 'keyword'],
        [/\\[^a-zA-Z@]/, 'keyword'],
        [/\$\$[\s\S]*?\$\$/, 'string'],
        [/\$[^$\n]*\$/, 'string'],
        [/[{}[\]]/, 'delimiter.bracket'],
      ],
    },
  })
}

loader.config({ monaco })
