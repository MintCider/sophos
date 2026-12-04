import { h, type VNodeChild } from 'vue'
import type { SelectOption } from 'naive-ui'
import SubjectAvatar, { type AvatarSubjectType } from '@/components/SubjectAvatar.vue'

export interface AvatarSelectOption extends SelectOption {
  avatarId?: number
  avatarName?: string
}

export function createAvatarOptionRenderer(
  type: AvatarSubjectType,
  opts?: {
    size?: number
    skipValues?: Array<string | number>
  },
) {
  const size = opts?.size ?? 22
  const skip = new Set(opts?.skipValues ?? [])

  return (option: SelectOption): VNodeChild => {
    const label = String(option.label ?? '')
    const rawValue = option.value
    if (rawValue !== undefined && skip.has(rawValue as string | number)) {
      return label
    }
    const avatarOption = option as AvatarSelectOption
    const id = avatarOption.avatarId ?? Number(rawValue)
    if (!Number.isInteger(id) || id <= 0) {
      return label
    }
    return h(
      'div',
      {
        style: {
          display: 'inline-flex',
          alignItems: 'center',
          gap: '8px',
          minWidth: 0,
          maxWidth: '100%',
        },
      },
      [
        h(SubjectAvatar, {
          type,
          id,
          name: avatarOption.avatarName ?? label,
          size,
        }),
        h(
          'span',
          {
            style: {
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            },
          },
          label,
        ),
      ],
    )
  }
}
