import { BlockLeave } from '@/components/block-leave'
import { CreateVmForm, useCreateVmDraft } from './create-vm-form'

// Only Codex can reach the legacy creation form in the Linux fork.
export default function CodexCreate({
  onDone,
}: {
  onDone: (platform?: 'claude' | 'gpt') => void
}) {
  const draft = useCreateVmDraft({
    codexOnly: true,
    onCreated: () => onDone('gpt'),
  })
  return (
    <>
      {draft.create.isPending ? <BlockLeave /> : null}
      <CreateVmForm
        draft={draft}
        variant='dialog'
        hidePlatform
        onCancel={() => onDone()}
      />
    </>
  )
}
