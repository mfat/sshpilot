/* SPDX-License-Identifier: LGPL-2.1-or-later
 * Copyright 2026 mFat <newmfat@gmail.com> and the gtkghostty contributors
 */
#include "gtk-ghostty-version.h"

/**
 * gtk_ghostty_get_major_version:
 *
 * For `GTK_GHOSTTY_MAJOR_VERSION` of the library in use, which may be newer than
 * the headers a program was compiled with.
 *
 * Returns: the major version of the library that is running
 *
 * Since: 0.10.0
 */
guint
gtk_ghostty_get_major_version (void)
{
  return GTK_GHOSTTY_MAJOR_VERSION;
}

/**
 * gtk_ghostty_get_minor_version:
 *
 * For `GTK_GHOSTTY_MINOR_VERSION` of the library in use.
 *
 * Returns: the minor version of the library that is running
 *
 * Since: 0.10.0
 */
guint
gtk_ghostty_get_minor_version (void)
{
  return GTK_GHOSTTY_MINOR_VERSION;
}

/**
 * gtk_ghostty_get_micro_version:
 *
 * For `GTK_GHOSTTY_MICRO_VERSION` of the library in use.
 *
 * Returns: the micro version of the library that is running
 *
 * Since: 0.10.0
 */
guint
gtk_ghostty_get_micro_version (void)
{
  return GTK_GHOSTTY_MICRO_VERSION;
}
