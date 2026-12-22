/* SPDX-License-Identifier: LGPL-2.1-or-later
 * Copyright 2026 mFat <newmfat@gmail.com> and the gtkghostty contributors
 */
/* The visible text as GtkAccessibleText wants it: one string with offsets in
 * characters, and what changed in it.
 *
 * Rows the terminal wrapped are one line, so that words are not cut. Rows
 * below the last text and the cursor are left out, so that new output is an
 * insertion at the end. When output scrolls, the rows that left are removed
 * from the start and the new ones added at the end: a screen reader then
 * speaks the new lines and not the whole screen again.
 *
 * The text is a copy, replaced step by step while the changes are reported:
 * GTK reads removed text back before it goes and new text once it is there. */

#include "gtk-ghostty-accessible.h"

#include <ghostty/vt.h>

typedef struct
{
  gunichar c;
  guint16 row, column;     /* the cell its grapheme starts in */
  guint8 width;            /* of the grapheme in cells; 0 for a line break */
} Char;

struct _GtkGhosttyAccessible
{
  GArray *chars;
  guint last_row;
  guint caret;
  gboolean filled;
};

GtkGhosttyAccessible *
gtk_ghostty_accessible_new (void)
{
  GtkGhosttyAccessible *self = g_new0 (GtkGhosttyAccessible, 1);
  self->chars = g_array_new (FALSE, FALSE, sizeof (Char));
  return self;
}

void
gtk_ghostty_accessible_free (GtkGhosttyAccessible *self)
{
  g_array_unref (self->chars);
  g_free (self);
}

static inline Char *
char_at (GArray *chars, guint i)
{
  return &g_array_index (chars, Char, i);
}

/* Returns the column after the text. */
static guint
append_text (GArray *chars, const char *text, guint row)
{
  glong n = 0;
  gunichar *cps = g_utf8_to_ucs4_fast (text, -1, &n);
  guint column = 0;
  for (glong i = 0; i < n;)
    {
      uint8_t width = 1;
      size_t count = ghostty_unicode_grapheme_width ((const uint32_t *) cps + i, (size_t) (n - i), &width);
      glong end = MIN (n, i + (glong) MAX (count, 1));
      for (; i < end; i++)
        {
          Char c = { cps[i], (guint16) row, (guint16) column, width };
          g_array_append_val (chars, c);
        }
      column += width;
    }
  g_free (cps);
  return column;
}

/* The start of each row in @chars; a row without text has an empty range. */
static guint *
row_starts (GArray *chars, guint n_rows)
{
  guint *starts = g_new (guint, n_rows + 1);
  guint i = 0;
  for (guint row = 0; row < n_rows; row++)
    {
      while (i < chars->len && char_at (chars, i)->row < row)
        i++;
      starts[row] = i;
    }
  starts[n_rows] = chars->len;
  return starts;
}

static gboolean
same_text (GArray *a, guint a_start, guint a_end, GArray *b, guint b_start, guint b_end)
{
  if (a_end - a_start != b_end - b_start)
    return FALSE;
  for (guint i = 0; i < a_end - a_start; i++)
    if (char_at (a, a_start + i)->c != char_at (b, b_start + i)->c)
      return FALSE;
  return TRUE;
}

/* How many rows of the old text left at the top: the smallest number for
 * which what is left of it begins the new text. The last old row may have
 * grown since. 0 also when there is no such number. */
static guint
rows_scrolled (GArray *old, guint n_old, GArray *new, guint n_new)
{
  guint *old_starts = row_starts (old, n_old), *new_starts = row_starts (new, n_new);
  guint found = 0;
  for (guint shift = 0; shift < n_old; shift++)
    {
      guint kept = n_old - shift, i;
      guint last = old_starts[n_old - 1], length = old->len - last, at;
      if (kept > n_new)
        continue;
      for (i = 0; i + 1 < kept; i++)
        if (!same_text (old, old_starts[shift + i], old_starts[shift + i + 1],
                        new, new_starts[i], new_starts[i + 1]))
          break;
      if (i + 1 < kept)
        continue;
      at = new_starts[kept - 1];
      while (length > 0 && char_at (old, last + length - 1)->c == ' ')
        length--;  /* up to the cursor only */
      if (kept == 1 && length == 0)
        break;     /* an empty row says nothing */
      if (at + length > new->len || !same_text (old, last, last + length, new, at, at + length))
        continue;
      found = shift;
      break;
    }
  g_free (old_starts);
  g_free (new_starts);
  return found;
}

/* The rows on screen now. The caret is where the cursor is; @caret_row is -1
 * when that is out of view, and the caret goes to the end. */
void
gtk_ghostty_accessible_update (GtkGhosttyAccessible *self, GtkAccessibleText *widget,
                               const GtkGhosttyAccessibleRow *rows, guint n_rows, guint columns,
                               int caret_row, guint caret_column)
{
  GArray *new = g_array_new (FALSE, FALSE, sizeof (Char)), *old = self->chars;
  guint caret = G_MAXUINT, scrolled, prefix = 0, suffix = 0, shorter;
  gboolean changed = FALSE;

  while (n_rows > 1 && (int) n_rows - 1 > caret_row && rows[n_rows - 1].text[0] == '\0')
    n_rows--;
  for (guint row = 0; row < n_rows; row++)
    {
      guint start = new->len;
      guint column = append_text (new, rows[row].text, row);
      if ((int) row == caret_row)
        {
          /* Blanks up to the cursor: they were typed, or the program put it there. */
          for (; column < caret_column; column++)
            {
              Char blank = { ' ', (guint16) row, (guint16) column, 1 };
              g_array_append_val (new, blank);
            }
          for (caret = start; caret < new->len && char_at (new, caret)->column < caret_column; caret++)
            ;
        }
      if (row + 1 < n_rows && rows[row].wrapped && column < columns)
        {
          /* Blanks at the end of a full row are part of the line. A single
           * one before a wide character is not: that did not fit there. */
          guint first = new->len, width;
          append_text (new, rows[row + 1].text, row + 1);
          width = new->len > first ? char_at (new, first)->width : 0;
          g_array_set_size (new, first);
          if (width < 2 || columns - column > 1)
            for (; column < columns; column++)
              {
                Char blank = { ' ', (guint16) row, (guint16) column, 1 };
                g_array_append_val (new, blank);
              }
        }
      if (row + 1 < n_rows && !rows[row].wrapped)
        {
          Char line_break = { '\n', (guint16) row, (guint16) column, 0 };
          g_array_append_val (new, line_break);
        }
    }
  caret = MIN (caret, new->len);

  if (!self->filled)
    {
      /* Nobody has seen the old text: there was none. */
      self->filled = TRUE;
      self->chars = new;
      g_array_unref (old);
      self->caret = caret;
      self->last_row = n_rows > 0 ? n_rows - 1 : 0;
      return;
    }

  scrolled = n_rows > 0 ? rows_scrolled (old, self->last_row + 1, new, n_rows) : 0;
  if (scrolled > 0)
    {
      guint *starts = row_starts (old, self->last_row + 1);
      guint gone = starts[scrolled];
      g_free (starts);
      if (gone > 0)
        {
          gtk_accessible_text_update_contents (widget, GTK_ACCESSIBLE_TEXT_CONTENT_CHANGE_REMOVE, 0, gone);
          g_array_remove_range (old, 0, gone);
          self->caret = self->caret > gone ? self->caret - gone : 0;
          changed = TRUE;
        }
    }

  shorter = MIN (old->len, new->len);
  while (prefix < shorter && char_at (old, prefix)->c == char_at (new, prefix)->c)
    prefix++;
  while (suffix < shorter - prefix
         && char_at (old, old->len - 1 - suffix)->c == char_at (new, new->len - 1 - suffix)->c)
    suffix++;
  if (old->len > prefix + suffix)
    {
      gtk_accessible_text_update_contents (widget, GTK_ACCESSIBLE_TEXT_CONTENT_CHANGE_REMOVE,
                                           prefix, old->len - suffix);
      changed = TRUE;
    }
  changed = changed || self->caret != caret;
  self->chars = new;
  g_array_unref (old);
  self->caret = caret;
  self->last_row = n_rows > 0 ? n_rows - 1 : 0;
  if (new->len > prefix + suffix)
    {
      gtk_accessible_text_update_contents (widget, GTK_ACCESSIBLE_TEXT_CONTENT_CHANGE_INSERT,
                                           prefix, new->len - suffix);
      changed = TRUE;
    }
  if (changed)
    gtk_accessible_text_update_caret_position (widget);
}

GBytes *
gtk_ghostty_accessible_get_contents (GtkGhosttyAccessible *self, guint start, guint end)
{
  GString *text = g_string_new (NULL);
  gsize length;
  end = MIN (end, self->chars->len);
  for (guint i = start; i < end; i++)
    g_string_append_unichar (text, char_at (self->chars, i)->c);
  length = text->len;
  return g_bytes_new_take (g_string_free (text, FALSE), length);  /* a NUL follows */
}

GBytes *
gtk_ghostty_accessible_get_contents_at (GtkGhosttyAccessible *self, guint offset,
                                        GtkAccessibleTextGranularity granularity,
                                        guint *start, guint *end)
{
  GArray *chars = self->chars;
  guint length = chars->len, from, to;
  offset = MIN (offset, length);
  from = to = offset;
  switch (granularity)
    {
    case GTK_ACCESSIBLE_TEXT_GRANULARITY_CHARACTER:
      to = MIN (offset + 1, length);
      break;
    case GTK_ACCESSIBLE_TEXT_GRANULARITY_LINE:
      {
        guint row = offset < length ? char_at (chars, offset)->row : self->last_row;
        while (from > 0 && char_at (chars, from - 1)->row == row)
          from--;
        while (to < length && char_at (chars, to)->row == row)
          to++;
        break;
      }
    case GTK_ACCESSIBLE_TEXT_GRANULARITY_PARAGRAPH:
      while (from > 0 && char_at (chars, from - 1)->c != '\n')
        from--;
      while (to < length && char_at (chars, to)->c != '\n')
        to++;
      to = MIN (to + 1, length);
      break;
    case GTK_ACCESSIBLE_TEXT_GRANULARITY_WORD:
    case GTK_ACCESSIBLE_TEXT_GRANULARITY_SENTENCE:
      {
        /* From one start to the next, as GTK's own text widgets. */
        gboolean words = granularity == GTK_ACCESSIBLE_TEXT_GRANULARITY_WORD;
        GBytes *bytes = gtk_ghostty_accessible_get_contents (self, 0, length);
        gsize size;
        const char *text = g_bytes_get_data (bytes, &size);
        PangoLogAttr *attrs = g_new0 (PangoLogAttr, length + 1);
        if (size > 0)
          pango_get_log_attrs (text, (int) size, -1, pango_language_get_default (), attrs, (int) length + 1);
        while (from > 0 && !(words ? attrs[from].is_word_start : attrs[from].is_sentence_start))
          from--;
        if (to < length)
          to++;
        while (to < length && !(words ? attrs[to].is_word_start : attrs[to].is_sentence_start))
          to++;
        g_free (attrs);
        g_bytes_unref (bytes);
        break;
      }
    default:
      break;
    }
  *start = from;
  *end = to;
  return gtk_ghostty_accessible_get_contents (self, from, to);
}

guint
gtk_ghostty_accessible_get_caret (GtkGhosttyAccessible *self)
{
  return self->caret;
}

/* The offset of the character in a cell, or after it; past the end of a row,
 * that of its end. */
guint
gtk_ghostty_accessible_get_offset (GtkGhosttyAccessible *self, guint row, guint column, gboolean after)
{
  GArray *chars = self->chars;
  guint i = 0;
  while (i < chars->len && char_at (chars, i)->row < row)
    i++;
  while (i < chars->len && char_at (chars, i)->row == row && char_at (chars, i)->width > 0
         && char_at (chars, i)->column + char_at (chars, i)->width <= column)
    i++;
  if (after && i < chars->len && char_at (chars, i)->row == row && char_at (chars, i)->width > 0)
    {
      guint start = char_at (chars, i)->column;
      while (i < chars->len && char_at (chars, i)->row == row && char_at (chars, i)->column == start
             && char_at (chars, i)->width > 0)
        i++;
    }
  return i;
}

/* The cells a range covers, as one rectangle. */
gboolean
gtk_ghostty_accessible_get_cells (GtkGhosttyAccessible *self, guint start, guint end, GdkRectangle *cells)
{
  gboolean any = FALSE;
  for (guint i = start; i < MIN (MAX (end, start + 1), self->chars->len); i++)
    {
      Char *c = char_at (self->chars, i);
      GdkRectangle cell = { c->column, c->row, MAX (1, c->width), 1 };
      if (c->width == 0 && end > start + 1)
        continue;  /* a line break has no cell; alone, it is where the line ends */
      if (any)
        gdk_rectangle_union (cells, &cell, cells);
      else
        *cells = cell;
      any = TRUE;
    }
  return any;
}
