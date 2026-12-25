# -*- coding: utf-8 -*-
from calibre.customize import InterfaceActionBase


class CloudFormatSyncPlugin(InterfaceActionBase):
    name = 'Cloud Format Sync'
    description = (
        'Three-way cloud ebook format sync engine for Calibre '
        '(Local folder, WebDAV, OneDrive with Device Code Flow & Delta API).'
    )
    supported_platforms = ['windows', 'osx', 'linux']
    author = 'qishan'
    version = (0, 9, 7)
    minimum_calibre_version = (5, 0, 0)
    actual_plugin = 'calibre_plugins.cloud_format_sync.ui:CloudFormatSyncAction'

    def is_customizable(self):
        # All settings now live in the toolbar drop-down: "本库同步方案"
        # (per-library multi-scheme list) and "账号设置" (global accounts).
        # Keep the legacy ConfigWidget out of Calibre's preferences gear so
        # there is only ONE place to edit accounts and schemes.
        return False

    def config_widget(self):
        from calibre_plugins.cloud_format_sync.config import ConfigWidget
        return ConfigWidget()

    def save_settings(self, config_widget):
        config_widget.save_settings()
        if self.actual_plugin_ is not None:
            self.actual_plugin_.apply_settings()
