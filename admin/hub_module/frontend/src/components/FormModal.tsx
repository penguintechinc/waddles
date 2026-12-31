/**
 * Drop-in wrapper for react-libs FormModalBuilder that restores the custom
 * zod type-error messages lost under zod 4 (see lib/formFieldSchemas.js).
 */
import { useMemo } from 'react';
import {
  FormModalBuilder as LibFormModalBuilder,
  type FormField,
  type FormModalBuilderProps,
} from '@penguintechinc/react-libs';
import { withZod4TypeMessages } from '../lib/formFieldSchemas';

export interface WrappedFormModalBuilderProps extends FormModalBuilderProps {
  /** Optional server-side submission error rendered above the modal backdrop. */
  submitError?: string | null;
}

/**
 * Renders FormModalBuilder with its fields passed through withZod4TypeMessages
 * and an optional top-layered submitError banner so server errors stay visible.
 */
export function FormModalBuilder({ fields, submitError, ...props }: WrappedFormModalBuilderProps) {
  const patched = useMemo(() => withZod4TypeMessages(fields) as FormField[], [fields]);
  const alertZIndex = (props.zIndex ?? 9999) + 1;
  return (
    <>
      <LibFormModalBuilder fields={patched} {...props} />
      {props.isOpen && submitError ? (
        <div
          role="alert"
          style={{ zIndex: alertZIndex }}
          className="fixed top-4 left-1/2 -translate-x-1/2 max-w-lg w-[calc(100%-2rem)] bg-red-950/95 border border-red-500 text-red-200 px-4 py-3 rounded-lg shadow-xl text-sm"
        >
          {submitError}
        </div>
      ) : null}
    </>
  );
}

export default FormModalBuilder;
