/* SPDX-License-Identifier: GPL-3.0-or-later */
/* frdp-clipboard-text.h — WinPR's name for UTF-8 clipboard text
 *
 * Copyright (C) 2026 mFat
 */
#pragma once

#include <glib.h>
#include <winpr/clipboard.h>

G_BEGIN_DECLS

/* The wClipboard format id that holds UTF-8 text and converts to and from
 * CF_UNICODETEXT, for the FreeRDP version this runs against. */
guint32 frdp_clipboard_text_format (wClipboard *system);

G_END_DECLS
