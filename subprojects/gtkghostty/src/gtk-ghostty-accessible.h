/* SPDX-License-Identifier: LGPL-2.1-or-later
 * Copyright 2026 mFat <newmfat@gmail.com> and the gtkghostty contributors
 */
/* What assistive technologies are told is in the terminal. Private. */
#pragma once

#include <gtk/gtk.h>

G_BEGIN_DECLS

typedef struct _GtkGhosttyAccessible GtkGhosttyAccessible;

typedef struct
{
  char *text;            /* without trailing blanks */
  gboolean wrapped;      /* goes on in the next row */
  guint columns;         /* then: how many hold text or blanks of the line */
} GtkGhosttyAccessibleRow;

GtkGhosttyAccessible *gtk_ghostty_accessible_new  (void);
void     gtk_ghostty_accessible_free         (GtkGhosttyAccessible *self);

void     gtk_ghostty_accessible_update       (GtkGhosttyAccessible *self, GtkAccessibleText *widget,
                                              const GtkGhosttyAccessibleRow *rows, guint n_rows,
                                              int caret_row, guint caret_column);

GBytes  *gtk_ghostty_accessible_get_contents (GtkGhosttyAccessible *self, guint start, guint end);
GBytes  *gtk_ghostty_accessible_get_contents_at (GtkGhosttyAccessible *self, guint offset,
                                              GtkAccessibleTextGranularity granularity,
                                              guint *start, guint *end);
guint    gtk_ghostty_accessible_get_caret    (GtkGhosttyAccessible *self);
guint    gtk_ghostty_accessible_get_offset   (GtkGhosttyAccessible *self, guint row, guint column, gboolean after);
gboolean gtk_ghostty_accessible_get_cells    (GtkGhosttyAccessible *self, guint start, guint end,
                                              GdkRectangle *cells);

G_END_DECLS
