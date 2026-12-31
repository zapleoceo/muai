#!/bin/bash
# Поле «скрипт установки» облачной среды: одинаковое у всех поставщиков, секретов нет.
set -e
rm -rf /opt/vera-setup
git clone -q --depth 1 https://github.com/zapleoceo/muai.git /opt/vera-setup
bash /opt/vera-setup/vera3/scripts/cloud_setup.sh
