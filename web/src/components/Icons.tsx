import type { ModelFamily } from '../types'

/** Bold solid interlocking state-transition emblem — zero translucency, sharp negative space */
export function SLBLogo({ className = 'h-7 w-7' }: { className?: string }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 32 32"
      fill="none"
      aria-hidden="true"
      className={className}
    >
      {/* Upper-left solid state block stepping right into a 45° bevel */}
      <path
        d="M3 4H21L26 9V14.5H13.5L9.5 18.5H3V4Z"
        fill="currentColor"
      />
      {/* Lower-right interlocking transition block in solid brand cobalt */}
      <path
        d="M29 28H11L6 23V17.5H18.5L22.5 13.5H29V28Z"
        fill="var(--brand)"
      />
    </svg>
  )
}

export function GitHubIcon({ className = 'size-4' }: { className?: string }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
    >
      <path d="M15 22v-4a4.8 4.8 0 0 0-1-3.5c3 0 6-2 6-5.5.08-1.25-.27-2.48-1-3.5.28-1.15.28-2.35 0-3.5 0 0-1 0-3 1.5-2.64-.5-5.36-.5-8 0C6 2 5 2 5 2c-.3 1.15-.3 2.35 0 3.5A5.403 5.403 0 0 0 4 9c0 3.5 3 5.5 6 5.5-.39.49-.68 1.05-.85 1.65-.17.6-.22 1.23-.15 1.85v4" />
      <path d="M9 18c-4.51 2-5-2-7-2" />
    </svg>
  )
}

export function FamilyDot({ family, className = 'size-2.5' }: { family: ModelFamily; className?: string }) {
  return (
    <span
      aria-hidden="true"
      className={`inline-block shrink-0 rounded-full ${className}`}
      style={{ backgroundColor: familyColor(family) }}
    />
  )
}

export function familyColor(family: ModelFamily): string {
  switch (family) {
    case 'openai':
      return 'var(--family-openai)'
    case 'deepseek':
      return 'var(--family-deepseek)'
    case 'qwen':
      return 'var(--family-qwen)'
    case 'glm':
      return 'var(--family-glm)'
    case 'anthropic':
      return 'var(--family-anthropic)'
    case 'google':
      return 'var(--family-google)'
    case 'stepfun':
      return 'var(--family-stepfun)'
    case 'reference':
      return 'var(--family-reference)'
  }
}
