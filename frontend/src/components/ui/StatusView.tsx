import type { ReactNode } from 'react'
import { useI18n } from '@/i18n/context'
import { useErrorMessage } from '@/i18n/errors'
import { Button } from './Button'
import styles from './StatusView.module.css'

/**
 * `fillPage` when it stands in for a whole page: it then keeps the footer below the screen,
 * instead of showing it and pushing it away once the page arrives (a layout shift).
 */
export function Loading({ label, fillPage = false }: { label?: string; fillPage?: boolean }) {
  const { t } = useI18n()
  return (
    <div
      className={fillPage ? `${styles.loading} ${styles.fillPage}` : styles.loading}
      role="status"
    >
      <span className={styles.spinner} aria-hidden="true" />
      {label ?? t.common.loading}
    </div>
  )
}

export function ErrorView({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const { t } = useI18n()
  const message = useErrorMessage()
  return (
    <div className={styles.box} role="alert">
      <p className={styles.title}>{t.errors.loadFailed}</p>
      <p className={styles.body}>{message(error)}</p>
      {onRetry && (
        <Button variant="outline" onClick={onRetry}>
          {t.common.retry}
        </Button>
      )}
    </div>
  )
}

export function EmptyView({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className={styles.box}>
      <p className={styles.title}>{title}</p>
      {children}
    </div>
  )
}
