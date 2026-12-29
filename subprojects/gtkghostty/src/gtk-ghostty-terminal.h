/* SPDX-License-Identifier: LGPL-2.1-or-later
 * Copyright 2026 mFat <newmfat@gmail.com> and the gtkghostty contributors
 */
/* GtkGhosttyTerminal: a GTK4 terminal view over libghostty-vt.
 *
 * The widget renders a terminal byte stream the caller feeds it and reports
 * what should go back to the program. It never starts a process or opens a
 * PTY: connect GtkGhosttyTerminal::input and ::reply to your transport.
 */
#pragma once

#include <gtk/gtk.h>

#include "gtk-ghostty-visibility.h"

G_BEGIN_DECLS

/**
 * GtkGhosttyCursorShape:
 * @GTK_GHOSTTY_CURSOR_SHAPE_BLOCK: a filled cell
 * @GTK_GHOSTTY_CURSOR_SHAPE_IBEAM: a vertical bar
 * @GTK_GHOSTTY_CURSOR_SHAPE_UNDERLINE: a line under the cell
 *
 * The default cursor shape; programs can change it (DECSCUSR).
 */
typedef enum
{
  GTK_GHOSTTY_CURSOR_SHAPE_BLOCK = 0,
  GTK_GHOSTTY_CURSOR_SHAPE_IBEAM = 1,
  GTK_GHOSTTY_CURSOR_SHAPE_UNDERLINE = 2,
} GtkGhosttyCursorShape;

#define GTK_GHOSTTY_TYPE_CURSOR_SHAPE (gtk_ghostty_cursor_shape_get_type ())
GTK_GHOSTTY_API
GType gtk_ghostty_cursor_shape_get_type (void);

/**
 * GtkGhosttyProgressState:
 * @GTK_GHOSTTY_PROGRESS_STATE_NONE: nothing to show
 * @GTK_GHOSTTY_PROGRESS_STATE_NORMAL: under way
 * @GTK_GHOSTTY_PROGRESS_STATE_ERROR: it failed
 * @GTK_GHOSTTY_PROGRESS_STATE_INDETERMINATE: under way, without saying how far
 * @GTK_GHOSTTY_PROGRESS_STATE_PAUSED: it waits
 *
 * What a program reports of its progress (OSC 9;4).
 *
 * Since: 0.12.0
 */
typedef enum
{
  GTK_GHOSTTY_PROGRESS_STATE_NONE = 0,
  GTK_GHOSTTY_PROGRESS_STATE_NORMAL = 1,
  GTK_GHOSTTY_PROGRESS_STATE_ERROR = 2,
  GTK_GHOSTTY_PROGRESS_STATE_INDETERMINATE = 3,
  GTK_GHOSTTY_PROGRESS_STATE_PAUSED = 4,
} GtkGhosttyProgressState;

#define GTK_GHOSTTY_TYPE_PROGRESS_STATE (gtk_ghostty_progress_state_get_type ())
GTK_GHOSTTY_API
GType gtk_ghostty_progress_state_get_type (void);

/**
 * GtkGhosttyOptionAsAlt:
 * @GTK_GHOSTTY_OPTION_AS_ALT_NEVER: Option types characters (macOS default)
 * @GTK_GHOSTTY_OPTION_AS_ALT_ALWAYS: Option is Alt (Meta)
 * @GTK_GHOSTTY_OPTION_AS_ALT_LEFT: only the left Option is Alt
 * @GTK_GHOSTTY_OPTION_AS_ALT_RIGHT: only the right Option is Alt
 *
 * What the macOS Option key means; see
 * [method@GtkGhostty.Terminal.set_option_as_alt].
 *
 * Since: 0.4.0
 */
typedef enum
{
  GTK_GHOSTTY_OPTION_AS_ALT_NEVER = 0,
  GTK_GHOSTTY_OPTION_AS_ALT_ALWAYS = 1,
  GTK_GHOSTTY_OPTION_AS_ALT_LEFT = 2,
  GTK_GHOSTTY_OPTION_AS_ALT_RIGHT = 3,
} GtkGhosttyOptionAsAlt;

#define GTK_GHOSTTY_TYPE_OPTION_AS_ALT (gtk_ghostty_option_as_alt_get_type ())
GTK_GHOSTTY_API
GType gtk_ghostty_option_as_alt_get_type (void);

/**
 * GtkGhosttyEraseBinding:
 * @GTK_GHOSTTY_ERASE_AUTO: what the terminal's mode says (Backspace: DEL,
 *   or BS under DECBKM; Delete: the escape sequence)
 * @GTK_GHOSTTY_ERASE_ASCII_BACKSPACE: Control-H (0x08)
 * @GTK_GHOSTTY_ERASE_ASCII_DELETE: ASCII DEL (0x7f)
 * @GTK_GHOSTTY_ERASE_DELETE_SEQUENCE: the Delete escape sequence (CSI 3 ~)
 *
 * What the Backspace or Delete key sends; see
 * [method@GtkGhostty.Terminal.set_backspace_binding] and
 * [method@GtkGhostty.Terminal.set_delete_binding].
 *
 * Since: 0.10.0
 */
typedef enum
{
  GTK_GHOSTTY_ERASE_AUTO = 0,
  GTK_GHOSTTY_ERASE_ASCII_BACKSPACE = 1,
  GTK_GHOSTTY_ERASE_ASCII_DELETE = 2,
  GTK_GHOSTTY_ERASE_DELETE_SEQUENCE = 3,
} GtkGhosttyEraseBinding;

#define GTK_GHOSTTY_TYPE_ERASE_BINDING (gtk_ghostty_erase_binding_get_type ())
GTK_GHOSTTY_API
GType gtk_ghostty_erase_binding_get_type (void);

#define GTK_GHOSTTY_TYPE_TERMINAL (gtk_ghostty_terminal_get_type ())
GTK_GHOSTTY_API
G_DECLARE_FINAL_TYPE (GtkGhosttyTerminal, gtk_ghostty_terminal, GTK_GHOSTTY, TERMINAL, GtkWidget)

GTK_GHOSTTY_API
GtkWidget  *gtk_ghostty_terminal_new                (void);

GTK_GHOSTTY_API
void        gtk_ghostty_terminal_feed               (GtkGhosttyTerminal         *self,
                                                     GBytes                     *data);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_feed_data          (GtkGhosttyTerminal         *self,
                                                     const guint8               *data,
                                                     gsize                       length);

GTK_GHOSTTY_API
void        gtk_ghostty_terminal_paste_text         (GtkGhosttyTerminal         *self,
                                                     const char                 *text);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_paste_is_safe      (const char                 *text);

GTK_GHOSTTY_API
char       *gtk_ghostty_terminal_get_text           (GtkGhosttyTerminal         *self);

GTK_GHOSTTY_API
char       *gtk_ghostty_terminal_get_selected_text  (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_has_selection      (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_select_all         (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_unselect_all       (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_context_menu_model (GtkGhosttyTerminal     *self,
                                                         GMenuModel             *model);
GTK_GHOSTTY_API
GMenuModel *gtk_ghostty_terminal_get_context_menu_model (GtkGhosttyTerminal     *self);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_popup_context_menu (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_reset              (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_clear              (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_scroll_on_keystroke (GtkGhosttyTerminal    *self,
                                                          gboolean               value);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_get_scroll_on_keystroke (GtkGhosttyTerminal    *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_scroll_on_output (GtkGhosttyTerminal       *self,
                                                       gboolean                  value);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_get_scroll_on_output (GtkGhosttyTerminal       *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_copy_on_select (GtkGhosttyTerminal         *self,
                                                     gboolean                    value);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_get_copy_on_select (GtkGhosttyTerminal       *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_right_click_paste (GtkGhosttyTerminal      *self,
                                                        gboolean                 value);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_get_right_click_paste (GtkGhosttyTerminal       *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_backspace_binding (GtkGhosttyTerminal      *self,
                                                        GtkGhosttyEraseBinding   binding);
GTK_GHOSTTY_API
GtkGhosttyEraseBinding gtk_ghostty_terminal_get_backspace_binding (GtkGhosttyTerminal *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_delete_binding (GtkGhosttyTerminal         *self,
                                                     GtkGhosttyEraseBinding      binding);
GTK_GHOSTTY_API
GtkGhosttyEraseBinding gtk_ghostty_terminal_get_delete_binding (GtkGhosttyTerminal *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_get_cell_size      (GtkGhosttyTerminal         *self,
                                                     guint                      *width,
                                                     guint                      *height);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_padding        (GtkGhosttyTerminal         *self,
                                                     guint                       x,
                                                     guint                       y);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_copy_clipboard     (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_paste_clipboard    (GtkGhosttyTerminal         *self);

GTK_GHOSTTY_API
void        gtk_ghostty_terminal_scroll_lines       (GtkGhosttyTerminal         *self,
                                                     int                         lines);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_scroll_to_bottom   (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_scroll_to_prompt   (GtkGhosttyTerminal         *self,
                                                     int                         prompts);

GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_colors         (GtkGhosttyTerminal         *self,
                                                     const GdkRGBA              *foreground,
                                                     const GdkRGBA              *background,
                                                     const GdkRGBA              *cursor,
                                                     const GdkRGBA              *palette,
                                                     gsize                       palette_size);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_cursor_shape   (GtkGhosttyTerminal         *self,
                                                     GtkGhosttyCursorShape       shape);
GTK_GHOSTTY_API
GtkGhosttyCursorShape
            gtk_ghostty_terminal_get_cursor_shape   (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_cursor_blink   (GtkGhosttyTerminal         *self,
                                                     gboolean                    blink);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_scrollback_lines (GtkGhosttyTerminal       *self,
                                                       guint                     lines);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_font_scale     (GtkGhosttyTerminal         *self,
                                                     double                      scale);
GTK_GHOSTTY_API
double      gtk_ghostty_terminal_get_font_scale     (GtkGhosttyTerminal         *self);

GTK_GHOSTTY_API
char       *gtk_ghostty_terminal_get_selected_html  (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_set_encoding       (GtkGhosttyTerminal         *self,
                                                     const char                 *encoding);
GTK_GHOSTTY_API
const char *gtk_ghostty_terminal_get_encoding       (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_wheel_scroll_lines (GtkGhosttyTerminal     *self,
                                                         guint                   lines);
GTK_GHOSTTY_API
guint       gtk_ghostty_terminal_get_wheel_scroll_lines (GtkGhosttyTerminal     *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_touchpad_scroll_speed (GtkGhosttyTerminal  *self,
                                                            double               speed);
GTK_GHOSTTY_API
double      gtk_ghostty_terminal_get_touchpad_scroll_speed (GtkGhosttyTerminal  *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_option_as_alt  (GtkGhosttyTerminal         *self,
                                                     GtkGhosttyOptionAsAlt       option_as_alt);
GTK_GHOSTTY_API
GtkGhosttyOptionAsAlt gtk_ghostty_terminal_get_option_as_alt (GtkGhosttyTerminal *self);
GTK_GHOSTTY_API
const char *gtk_ghostty_terminal_get_current_directory_uri (GtkGhosttyTerminal  *self);

GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_search_set_pattern (GtkGhosttyTerminal         *self,
                                                     const char                 *pattern,
                                                     gboolean                    regex,
                                                     gboolean                    case_sensitive);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_search_find        (GtkGhosttyTerminal         *self,
                                                     gboolean                    backwards);

GTK_GHOSTTY_API
char       *gtk_ghostty_terminal_hyperlink_at       (GtkGhosttyTerminal         *self,
                                                     double                      x,
                                                     double                      y);
GTK_GHOSTTY_API
char       *gtk_ghostty_terminal_get_line_at        (GtkGhosttyTerminal         *self,
                                                     double                      x,
                                                     double                      y,
                                                     guint                      *column);
GTK_GHOSTTY_API
char       *gtk_ghostty_terminal_get_wrapped_line_at (GtkGhosttyTerminal        *self,
                                                     double                      x,
                                                     double                      y,
                                                     guint                      *row,
                                                     guint                      *column);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_hyperlink_extent_at (GtkGhosttyTerminal        *self,
                                                     double                      x,
                                                     double                      y,
                                                     guint                      *start_column,
                                                     guint                      *end_column);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_hovered_link   (GtkGhosttyTerminal         *self,
                                                     double                      y,
                                                     guint                       start_column,
                                                     guint                       end_column);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_hovered_link_rows (GtkGhosttyTerminal      *self,
                                                     double                      y,
                                                     guint                       rows_before,
                                                     guint                       start_column,
                                                     guint                       rows,
                                                     guint                       end_column);
GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_select_rows        (GtkGhosttyTerminal         *self,
                                                     double                      y,
                                                     guint                       rows_before,
                                                     guint                       start_column,
                                                     guint                       rows,
                                                     guint                       end_column);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_clear_hovered_link (GtkGhosttyTerminal         *self);

GTK_GHOSTTY_API
guint       gtk_ghostty_terminal_get_columns        (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
guint       gtk_ghostty_terminal_get_rows           (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_grid_size      (GtkGhosttyTerminal         *self,
                                                     guint                       columns,
                                                     guint                       rows);

GTK_GHOSTTY_API
const char *gtk_ghostty_terminal_get_title          (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
GtkGhosttyProgressState
            gtk_ghostty_terminal_get_progress_state (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
int         gtk_ghostty_terminal_get_progress       (GtkGhosttyTerminal         *self);
GTK_GHOSTTY_API
const char *gtk_ghostty_terminal_get_pointer_shape  (GtkGhosttyTerminal         *self);

GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_font_desc      (GtkGhosttyTerminal         *self,
                                                     const PangoFontDescription *font_desc);
GTK_GHOSTTY_API
PangoFontDescription *
            gtk_ghostty_terminal_get_font_desc      (GtkGhosttyTerminal         *self);

GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_get_legacy_keyboard (GtkGhosttyTerminal        *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_legacy_keyboard (GtkGhosttyTerminal        *self,
                                                      gboolean                   legacy);

GTK_GHOSTTY_API
gboolean    gtk_ghostty_terminal_get_pull_history_on_grow (GtkGhosttyTerminal   *self);
GTK_GHOSTTY_API
void        gtk_ghostty_terminal_set_pull_history_on_grow (GtkGhosttyTerminal   *self,
                                                           gboolean              pull);

G_END_DECLS
