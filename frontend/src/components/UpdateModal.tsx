import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import {
  AlertTriangle,
  ArrowUpCircle,
  CheckCircle2,
  Download,
  ExternalLink,
  Loader2,
  RotateCw,
  ShieldCheck,
  X,
} from 'lucide-react'
import type {
  UpdateApplyResponse,
  UpdateCheckResponse,
  UpdateInstallerDownloadResponse,
} from '../types'

interface UpdateModalProps {
  confirmDrafts: () => boolean
  open: boolean
  info: UpdateCheckResponse | null
  applying: boolean
  applyResult: UpdateApplyResponse | null
  downloadingInstaller?: boolean
  installerResult?: UpdateInstallerDownloadResponse | null
  onClose: () => void
  onApplyUpdate: () => Promise<void>
  onDownloadInstaller?: () => Promise<void>
  onSkipVersion: (version: string) => Promise<void>
}

function openExternalLink(url: string) {
  if (!url) return
  if (window.paperDesktop?.openExternalUrl) {
    window.paperDesktop.openExternalUrl(url).catch(() => {})
  } else {
    window.open(url, '_blank', 'noopener,noreferrer')
  }
}

function formatDate(iso?: string): string {
  if (!iso) return ''
  try {
    const d = new Date(iso)
    if (Number.isNaN(d.getTime())) return ''
    return d.toLocaleDateString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit' })
  } catch {
    return ''
  }
}

export function UpdateModal({
  confirmDrafts,
  open,
  info,
  applying,
  applyResult,
  downloadingInstaller = false,
  installerResult = null,
  onClose,
  onApplyUpdate,
  onDownloadInstaller,
  onSkipVersion,
}: UpdateModalProps) {
  if (!open || !info) return null

  const isDesktop = Boolean(window.paperDesktop?.isDesktop)
  const publishedDate = formatDate(info.published_at)
  const busy = applying || downloadingInstaller
  const gitUpdateSucceeded = Boolean(applyResult?.ok && applyResult.needs_restart)
  const installerReady = Boolean(installerResult?.ok && installerResult.verified && installerResult.installer_path &&
    installerResult.github_repo === info.github_repo && installerResult.tag_name === info.tag_name &&
    installerResult.latest_version === info.latest_version && installerResult.file_name === info.recommended_asset?.name &&
    info.recommended_asset?.digest === 'sha256:' + installerResult.sha256)

  const handleRelaunch = () => {
    if (confirmDrafts() && window.paperDesktop?.relaunchApp) {
      window.paperDesktop.relaunchApp().catch(() => {})
    }
  }

  const handleLaunchInstaller = () => {
    if (!installerReady || !installerResult?.installer_path || !confirmDrafts()) return
    if (window.paperDesktop?.launchInstaller) {
      window.paperDesktop.launchInstaller(installerResult).then(result => {
        if (!result.ok) window.alert(result.error || '启动安装程序失败，请重新下载。')
      }).catch(() => window.alert('请重新检查更新并下载安装包。'))
    } else if (window.paperDesktop?.showItemInFolder) {
      window.paperDesktop.showItemInFolder(installerResult.installer_path).catch(() => {})
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[1px] flex items-center justify-center p-4"
      onClick={() => !busy && onClose()}
    >
      <div
        className="w-full max-w-[560px] rounded-2xl border border-[var(--pw-border)] bg-[var(--pw-bg-elevated)] text-[var(--pw-text-primary)] shadow-2xl overflow-hidden flex flex-col max-h-[85vh]"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="px-5 py-4 border-b border-[var(--pw-border)] bg-[var(--pw-bg-surface)] flex items-start justify-between gap-3">
          <div className="flex items-start gap-3 min-w-0">
            <div className="w-9 h-9 rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] flex items-center justify-center shrink-0 mt-0.5">
              <ArrowUpCircle className="w-5 h-5 text-emerald-600 dark:text-emerald-400" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <h2 className="text-[15px] font-semibold">发现新版本，是否立即更新？</h2>
                <span className="px-2 py-0.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] font-mono text-xs text-[var(--pw-text-secondary)]">
                  v{info.current_version} → v{info.latest_version}
                </span>
              </div>
              <p className="text-xs text-[var(--pw-text-muted)] mt-1">
                {info.release_name || info.tag_name}
                {publishedDate ? ` · 发布于 ${publishedDate}` : ''}
                {` · ${info.github_repo}`}
              </p>
            </div>
          </div>

          <button
            type="button"
            disabled={busy}
            onClick={onClose}
            className="p-1.5 rounded-lg text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] disabled:opacity-40"
            title="关闭"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Body */}
        <div className="p-5 overflow-y-auto space-y-4 text-sm">
          {/* Release Notes */}
          <div className="space-y-1.5">
            <div className="text-xs font-medium text-[var(--pw-text-muted)] uppercase tracking-wider">
              更新日志 (Release Notes)
            </div>
            <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] p-3.5 max-h-56 overflow-y-auto prose prose-sm dark:prose-invert max-w-none text-[13px] leading-relaxed">
              {info.release_notes?.trim() ? (
                <ReactMarkdown remarkPlugins={[remarkGfm]}>{info.release_notes}</ReactMarkdown>
              ) : (
                <p className="text-[var(--pw-text-muted)] m-0">该版本未附带详细更新说明，可前往 GitHub Release 页面查看提交记录。</p>
              )}
            </div>
          </div>

          {/* Dirty Working Tree Notice (Git Mode) */}
          {info.update_mode === 'git' && info.git_dirty && !applyResult && (
            <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3 text-xs text-amber-800 dark:text-amber-200 space-y-1.5">
              <div className="flex items-center gap-1.5 font-medium">
                <AlertTriangle className="w-4 h-4 shrink-0" />
                <span>检测到本地源码目录存在未提交改动，已自动禁用覆盖式更新</span>
              </div>
              <p className="opacity-90 leading-relaxed">
                为防止覆盖您的本地修改，请先提交或暂存以下改动后再使用一键更新，或点击下方按钮前往 GitHub 查看：
              </p>
              {info.git_dirty_files && info.git_dirty_files.length > 0 && (
                <div className="font-mono text-[11.5px] opacity-85 bg-black/5 dark:bg-white/5 rounded-lg px-2.5 py-1.5 max-h-24 overflow-y-auto">
                  {info.git_dirty_files.join('\n')}
                </div>
              )}
            </div>
          )}

          {/* Applying Progress (Git) */}
          {applying && (
            <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] p-3.5 flex items-center gap-2.5 text-[13px] text-[var(--pw-text-secondary)]">
              <Loader2 className="w-4 h-4 animate-spin shrink-0 text-[var(--pw-text-primary)]" />
              <span>正在从 GitHub 拉取 {info.tag_name} 并同步依赖与前端构建，请稍候（通常需要 20–40 秒）…</span>
            </div>
          )}

          {/* Downloading Progress (Installer) */}
          {downloadingInstaller && (
            <div className="rounded-xl border border-[var(--pw-border)] bg-[var(--pw-bg-subtle)] p-3.5 flex items-center gap-2.5 text-[13px] text-[var(--pw-text-secondary)]">
              <Loader2 className="w-4 h-4 animate-spin shrink-0 text-[var(--pw-text-primary)]" />
              <span>
                正在从 GitHub 官方域名下载 {info.recommended_asset?.name || '新版安装程序'} 并校验 SHA-256，请稍候…
              </span>
            </div>
          )}

          {/* Installer Verified Ready */}
          {installerReady && installerResult && (
            <div className="rounded-xl border border-emerald-500/35 bg-emerald-500/10 p-3.5 text-xs text-emerald-800 dark:text-emerald-200 space-y-1.5">
              <div className="flex items-center gap-2 font-semibold text-[13px]">
                <ShieldCheck className="w-4 h-4 shrink-0" />
                <span>安装包下载完成且 SHA-256 校验通过</span>
              </div>
              <div className="font-mono text-[11.5px] opacity-90 break-all">
                文件：{installerResult.file_name}
                {installerResult.sha256 ? `\nSHA-256：${installerResult.sha256}` : ''}
              </div>
              {!isDesktop && (
                <p className="pt-1 opacity-90">
                  安装程序已保存至 <span className="font-mono">{installerResult.installer_path}</span>，请关闭当前服务后运行安装。
                </p>
              )}
            </div>
          )}

          {/* Installer Download Error */}
          {installerResult && !installerResult.ok && (
            <div className="rounded-xl border border-rose-500/35 bg-rose-500/10 p-3.5 text-xs text-rose-700 dark:text-rose-300 space-y-1.5">
              <div className="flex items-center gap-1.5 font-semibold text-[13px]">
                <AlertTriangle className="w-4 h-4 shrink-0" />
                <span>安装包下载或校验失败</span>
              </div>
              <p className="leading-relaxed whitespace-pre-wrap">{installerResult.error || '未知错误'}</p>
            </div>
          )}

          {/* Git Apply Result: Success */}
          {applyResult && applyResult.ok && (
            <div className="rounded-xl border border-emerald-500/35 bg-emerald-500/10 p-3.5 text-xs text-emerald-800 dark:text-emerald-200 space-y-2">
              <div className="flex items-center gap-2 font-semibold text-[13px]">
                <CheckCircle2 className="w-4 h-4 shrink-0" />
                <span>
                  {applyResult.already_up_to_date
                    ? `当前代码已同步至 v${applyResult.updated_to}`
                    : `已成功更新至 v${applyResult.updated_to}`}
                </span>
              </div>
              {applyResult.steps.length > 0 && (
                <ul className="list-disc pl-4 space-y-0.5 opacity-90">
                  {applyResult.steps.map((s, idx) => (
                    <li key={idx}>{s}</li>
                  ))}
                </ul>
              )}
              {applyResult.needs_restart && !isDesktop && (
                <p className="font-medium pt-1">
                  当前运行在浏览器模式，请重新启动本地服务（start.ps1）后刷新页面即可生效。
                </p>
              )}
            </div>
          )}

          {/* Git Apply Result: Failure */}
          {applyResult && !applyResult.ok && (
            <div className="rounded-xl border border-rose-500/35 bg-rose-500/10 p-3.5 text-xs text-rose-700 dark:text-rose-300 space-y-1.5">
              <div className="flex items-center gap-1.5 font-semibold text-[13px]">
                <AlertTriangle className="w-4 h-4 shrink-0" />
                <span>自动更新未能完成</span>
              </div>
              <p className="leading-relaxed whitespace-pre-wrap">{applyResult.error || '未知错误'}</p>
            </div>
          )}
        </div>

        {/* Footer Actions */}
        <div className="px-5 py-3.5 border-t border-[var(--pw-border)] bg-[var(--pw-bg-surface)] flex items-center justify-between gap-2 flex-wrap">
          <div className="flex items-center gap-2">
            {!gitUpdateSucceeded && !installerReady && (
              <button
                type="button"
                disabled={busy}
                onClick={() => onSkipVersion(info.latest_version)}
                className="h-8 px-2.5 rounded-lg text-xs text-[var(--pw-text-muted)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)] disabled:opacity-40"
              >
                跳过此版本
              </button>
            )}
            <button
              type="button"
              onClick={() => openExternalLink(info.html_url)}
              className="inline-flex items-center gap-1 h-8 px-2.5 rounded-lg text-xs text-[var(--pw-text-secondary)] hover:text-[var(--pw-text-primary)] hover:bg-[var(--pw-bg-hover)]"
            >
              <ExternalLink className="w-3.5 h-3.5" />
              <span>GitHub Release</span>
            </button>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={onClose}
              className="h-9 px-3.5 rounded-full border border-[var(--pw-border)] bg-[var(--pw-bg-surface)] hover:bg-[var(--pw-bg-hover)] text-[13px] text-[var(--pw-text-secondary)] disabled:opacity-40"
            >
              {gitUpdateSucceeded || installerReady ? '稍后处理' : '暂不更新'}
            </button>

            {installerReady && isDesktop ? (
              <button
                type="button"
                onClick={handleLaunchInstaller}
                className="inline-flex items-center gap-1.5 h-9 px-4 rounded-full bg-emerald-600 hover:bg-emerald-500 text-white font-medium text-[13px]"
              >
                <ShieldCheck className="w-3.5 h-3.5" />
                <span>退出并启动安装程序</span>
              </button>
            ) : gitUpdateSucceeded && isDesktop ? (
              <button
                type="button"
                onClick={handleRelaunch}
                className="inline-flex items-center gap-1.5 h-9 px-4 rounded-full bg-emerald-600 hover:bg-emerald-500 text-white font-medium text-[13px]"
              >
                <RotateCw className="w-3.5 h-3.5" />
                <span>立即重启应用</span>
              </button>
            ) : info.update_mode === 'installer' && info.can_download_installer && onDownloadInstaller ? (
              <button
                type="button"
                disabled={busy}
                onClick={onDownloadInstaller}
                className="inline-flex items-center gap-1.5 h-9 px-4 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-50 font-medium text-[13px]"
              >
                {downloadingInstaller ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Download className="w-3.5 h-3.5" />
                )}
                <span>{downloadingInstaller ? '下载校验中...' : '下载并校验安装包'}</span>
              </button>
            ) : info.can_auto_apply ? (
              <button
                type="button"
                disabled={busy}
                onClick={onApplyUpdate}
                className="inline-flex items-center gap-1.5 h-9 px-4 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 disabled:opacity-50 font-medium text-[13px]"
              >
                {applying ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Download className="w-3.5 h-3.5" />}
                <span>{applying ? '正在更新...' : '立即更新'}</span>
              </button>
            ) : (
              <button
                type="button"
                onClick={() => openExternalLink(info.recommended_asset?.download_url || info.html_url)}
                className="inline-flex items-center gap-1.5 h-9 px-4 rounded-full bg-[var(--pw-accent)] text-[var(--pw-accent-fg)] hover:opacity-90 font-medium text-[13px]"
              >
                <ExternalLink className="w-3.5 h-3.5" />
                <span>{info.recommended_asset ? '下载新版安装包' : '前往 GitHub 更新'}</span>
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
