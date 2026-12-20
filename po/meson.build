# Note: po/POTFILES.in lists Python sources only; Blueprint (.blp) templates
# must be compiled to .ui before extraction, so regenerate po/gsub.pot via
# `make pot` rather than the Meson `gsub-pot` target.
i18n.gettext('gsub',
  preset: 'glib',
  args: [
    '--keyword=N_',
    '--keyword=ngettext:1,2',
  ],
)
