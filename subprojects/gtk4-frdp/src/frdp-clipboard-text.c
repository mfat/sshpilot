/* SPDX-License-Identifier: GPL-3.0-or-later */
/* frdp-clipboard-text.c — WinPR's name for UTF-8 clipboard text
 *
 * Copyright (C) 2026 mFat
 *
 * Before FreeRDP 3.35, WinPR's UTF-8 text format is "text/plain", and
 * "text/plain;charset=utf-8" has no converters. From 3.35 on, outside
 * Windows, "text/plain" means ASCII with \uXXXX escapes for every other
 * character (winpr/libwinpr/clipboard/synthetic.c, format_is_utf8), and
 * UTF-8 is "text/plain;charset=utf-8". Asking for "text/plain" there turns
 * "ü" pasted from the server into the six characters "\u00fc".
 */
#include "frdp-clipboard-text.h"

#include <stdlib.h>
#include <winpr/user.h>

#define TEXT_UTF8    "text/plain;charset=utf-8"
#define TEXT_LEGACY  "text/plain"

guint32
frdp_clipboard_text_format (wClipboard *system)
{
  guint32  utf8 = ClipboardRegisterFormat (system, TEXT_UTF8);
  UINT32  *ids = NULL;
  UINT32   n = 0;
  gboolean usable = FALSE;

  /* ClipboardGetFormatIds lists the formats the data converts to, without
   * logging an error where there are none (ClipboardGetData would). */
  ClipboardLock (system);
  if (ClipboardSetData (system, utf8, "", 1))
    n = ClipboardGetFormatIds (system, &ids);
  for (UINT32 i = 0; i < n; i++)
    if (ids[i] == CF_UNICODETEXT)
      usable = TRUE;
  free (ids);
  ClipboardEmpty (system);
  ClipboardUnlock (system);

  return usable ? utf8 : ClipboardRegisterFormat (system, TEXT_LEGACY);
}
