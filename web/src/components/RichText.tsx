import { Fragment } from 'react'

interface RichTextProps {
  text: string
  codeClassName?: string
}

const DEFAULT_CODE_CLASS =
  'bg-secondary/80 px-1 py-0.5 font-mono text-[0.86em] break-words text-foreground'

function renderInlineCode(text: string, codeClassName: string) {
  return text.split(/(`[^`]+`)/g).map((part, idx) =>
    part.startsWith('`') && part.endsWith('`') ? (
      <code key={idx} className={codeClassName}>
        {part.slice(1, -1)}
      </code>
    ) : (
      <Fragment key={idx}>{part}</Fragment>
    ),
  )
}

export function RichText({ text, codeClassName = DEFAULT_CODE_CLASS }: RichTextProps) {
  const tokens = text.split(/(\*\*[^*]+\*\*)/g)
  return (
    <>
      {tokens.map((tok, idx) => {
        if (tok.startsWith('**') && tok.endsWith('**')) {
          return (
            <strong key={idx} className="font-medium text-foreground">
              {renderInlineCode(tok.slice(2, -2), codeClassName)}
            </strong>
          )
        }
        return <Fragment key={idx}>{renderInlineCode(tok, codeClassName)}</Fragment>
      })}
    </>
  )
}
