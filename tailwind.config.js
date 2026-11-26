/**
 * Tailwind CSS v3.4 config for the prebuilt stylesheet (speed plan WP4).
 *
 * Built by scripts/build_css.py (locally) and in the Dockerfile's `css`
 * stage, into app/static/css/tailwind.css (gitignored).
 *
 * The `theme` block is a verbatim port of the inline `tailwind.config`
 * that base.html still carries for TAILWIND_MODE=cdn. Keep the two in
 * step — tests/test_api/test_tailwind_build.py compares them.
 *
 * NOTE: `boxShadow` appears twice in `extend`. In a JS object literal the
 * later key wins, so the effective config only adds the `soft*` shadows
 * and the stock Tailwind sm/DEFAULT/md/lg/xl shadows stay in force. That
 * is how the CDN has always rendered the app, so it is kept on purpose.
 */
/* eslint-disable no-dupe-keys */
module.exports = {
    content: [
        './app/templates/**/*.html',
        './app/static/js/**/*.js',
        // Classes built in Python (web views, services, helpers).
        './app/**/*.py',
    ],
    theme: {
                extend: {
                    fontFamily: {
                        sans: ['Inter', '-apple-system', 'BlinkMacSystemFont', 'Segoe UI', 'Roboto', 'Helvetica Neue', 'Arial', 'sans-serif']
                    },
                    colors: {
                        // Primary - Navy (also exposed as `navy-*` so templates
                        // ported from the marketing site at C:\Dev\website\classup
                        // work with no renaming)
                        primary: {
                            50: '#f0f4f9',
                            100: '#dce4f0',
                            200: '#b9c9e1',
                            300: '#8aa5cc',
                            400: '#5a7eb3',
                            500: '#3a5f96',
                            600: '#1B3A6B',
                            700: '#162f56',
                            800: '#112442',
                            900: '#0c192d'
                        },
                        navy: {
                            50: '#f0f4f9',
                            100: '#dce4f0',
                            200: '#b9c9e1',
                            300: '#8aa5cc',
                            400: '#5a7eb3',
                            500: '#3a5f96',
                            600: '#1B3A6B',
                            700: '#162f56',
                            800: '#112442',
                            900: '#0c192d'
                        },
                        // Accent - Gold (also exposed as `gold-*` to match the
                        // marketing site's token names 1:1)
                        accent: {
                            50: '#fdf8eb',
                            100: '#f9edcc',
                            200: '#f3db99',
                            300: '#edc966',
                            400: '#e0ad3a',
                            500: '#C9962A',
                            600: '#a67a22',
                            700: '#835f1b',
                            800: '#604514',
                            900: '#3d2c0d'
                        },
                        gold: {
                            50: '#fdf8eb',
                            100: '#f9edcc',
                            200: '#f3db99',
                            300: '#edc966',
                            400: '#e0ad3a',
                            500: '#C9962A',
                            600: '#a67a22',
                            700: '#835f1b',
                            800: '#604514',
                            900: '#3d2c0d'
                        },
                        // Success - Emerald
                        success: {
                            50: '#ecfdf5',
                            100: '#d1fae5',
                            200: '#a7f3d0',
                            400: '#34d399',
                            500: '#16A34A',
                            600: '#059669',
                            700: '#047857',
                            800: '#065f46'
                        },
                        // Warning - Amber
                        warning: {
                            50: '#fffbeb',
                            100: '#fef3c7',
                            200: '#fde68a',
                            400: '#fbbf24',
                            500: '#f59e0b',
                            600: '#d97706',
                            700: '#b45309',
                            800: '#92400e'
                        },
                        // Error - Red
                        error: {
                            50: '#fff1f2',
                            100: '#ffe4e6',
                            200: '#fecdd3',
                            400: '#fb7185',
                            500: '#DC2626',
                            600: '#e11d48',
                            700: '#be123c',
                            800: '#9f1239'
                        },
                        // Info - Sky
                        info: {
                            50: '#f0f9ff',
                            100: '#e0f2fe',
                            400: '#38bdf8',
                            500: '#0ea5e9',
                            600: '#0284c7',
                            800: '#075985'
                        },
                        // Neutral - Slate
                        neutral: {
                            50: '#f8fafc',
                            100: '#f1f5f9',
                            200: '#e2e8f0',
                            300: '#cbd5e1',
                            400: '#94a3b8',
                            500: '#64748b',
                            600: '#475569',
                            700: '#334155',
                            800: '#1e293b',
                            900: '#0f172a'
                        }
                    },
                    boxShadow: {
                        'sm': '0 1px 2px 0 rgba(0, 0, 0, 0.05)',
                        'DEFAULT': '0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px 0 rgba(0, 0, 0, 0.06)',
                        'md': '0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06)',
                        'lg': '0 10px 15px -3px rgba(0, 0, 0, 0.1), 0 4px 6px -2px rgba(0, 0, 0, 0.05)',
                        'xl': '0 20px 25px -5px rgba(0, 0, 0, 0.1), 0 10px 10px -5px rgba(0, 0, 0, 0.04)'
                    },
                    borderRadius: {
                        'sm': '4px',
                        'DEFAULT': '6px',
                        'md': '8px',
                        'lg': '12px',
                        'xl': '16px',
                        // Soft Modern design system — rounded card + pill tokens
                        '3xl': '1.5rem',   // 24px — standard content card
                        '4xl': '2rem',     // 32px — hero / feature card
                    },
                    boxShadow: {
                        // Soft Modern — navy-tinted shadows used across the app
                        'soft':      '0 2px 8px -2px rgba(27, 58, 107, 0.08), 0 1px 3px -1px rgba(27, 58, 107, 0.05)',
                        'soft-md':   '0 8px 24px -8px rgba(27, 58, 107, 0.12), 0 2px 6px -2px rgba(27, 58, 107, 0.06)',
                        'soft-lg':   '0 20px 40px -12px rgba(27, 58, 107, 0.18), 0 6px 12px -6px rgba(27, 58, 107, 0.08)',
                        'soft-gold': '0 10px 30px -10px rgba(201, 150, 42, 0.45)',
                    },
                }
    },
    plugins: [],
};
