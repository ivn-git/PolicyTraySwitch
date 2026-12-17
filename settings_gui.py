#!/usr/bin/env python
# -*- coding: utf-8 -*-


import os
import sys
import logging
from logging.handlers import RotatingFileHandler
import json
from pathlib import Path
from build import CONFIG_FILE, APP_NAME, APP_NAME_LONG, APP_ICON_DIR, APP_ICON, \
                      LOG_FILE, LOG_LEVEL_DEF, LOG_FORMAT, LOG_NOISY_LIBRARES, LOG_BACKUP_COUNT, LOG_FILE_MAX_BYTES

import re
import threading
import queue
from urllib.parse import urlsplit
import tkinter as tk
from tkinter import ttk, messagebox
import tkinter.font as tkfont

import copy
from typing import Any

import requests
from keenetic_auth import (KeeneticClient, AuthError, normalize_url, uses_auth, save_password,
                           get_application_hash, get_instance_registry_path, save_token, load_token,
                           validate_token, mask_token)
import wmi
from PIL import Image, ImageTk 
import winreg

############################ Утилиты для работы с файлами, путями ##################################
# Корневая папка приложения (Внешняя папка, где лежит .exe или главный .py скрипт)
# Проверяем, что это ИМЕННО PyInstaller и ресурсы ИМЕННО распакованы
IS_PYINSTALLER = getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS')

# Корневая папка приложения (Внешняя папка, где лежит .exe или главный .py)
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

# Папка внутренних ресурсов (Временная папка сборки)
# Если это не PyInstaller, ресурсы берем из папки с кодом
DATA_DIR = sys._MEIPASS if IS_PYINSTALLER else APP_DIR


def get_app_path(*paths):
    """Путь РЯДОМ с исполняемым файлом (для логов, конфигов)."""
    return os.path.abspath(os.path.join(APP_DIR, *paths))


def get_data_path(*paths):
    """Путь ВНУТРИ ресурсов (для иконок, картинок, дефолтных файлов)."""
    return os.path.abspath(os.path.join(DATA_DIR, *paths))

def is_onedir_build():
    """Проверяет, что приложение скомпилировано именно в режиме --onedir"""
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        exe_dir = os.path.normpath(os.path.dirname(sys.executable)).lower()
        meipass = os.path.normpath(sys._MEIPASS).lower()       
        meipass_parent = os.path.dirname(meipass)
        return exe_dir == meipass or exe_dir == meipass_parent
    return False
############################## Функции для работы с сетью ###############################################
def get_current_interface_details():
    """
    Находит самый приоритетный активный интерфейс 
    и возвращает строго связанные между собой (IP, MAC, Gateway).
    """
    c = wmi.WMI()
    interfaces = c.Win32_NetworkAdapterConfiguration(IPEnabled=True)
    
    blacklist = ('virtual', 'vpn', 'tap', 'host-only', 'vbox', 'vmware', 'hyper-v', 'pseudo')
    valid_interfaces = []

    for interface in interfaces:
        desc = interface.Description.lower() if interface.Description else ""
        
        if any(word in desc for word in blacklist):
            log.debug(f"Пропущен виртуальный интерфейс: {interface.Description}")
            continue
            
        if interface.DefaultIPGateway:
            # Получаем метрику шлюза (GatewayCostMetric может быть списком, берем первый элемент)
            try:
                metric = int(interface.GatewayCostMetric[0]) if interface.GatewayCostMetric else 9999
            except (IndexError, ValueError, TypeError):
                metric = 9999
            
            valid_interfaces.append((metric, interface))
            
    if not valid_interfaces:
        log.debug("Не найдено подходящих физических интерфейсов с активным шлюзом.")
        return None, None, None  # Ничего не найдено

    # Сортируем: на самом верху окажется адаптер с наименьшей метрикой
    valid_interfaces.sort(key=lambda x: x[0])
    best_metric, best_interface = valid_interfaces[0]
    log.debug(f"Найден активный интерфейс: {best_interface.Description}")
    # 1. Извлекаем строго IPv4 адрес победившего адаптера
    target_ip = None
    for ip in best_interface.IPAddress:
        if ':' not in ip:
            target_ip = ip
            break
            
    # 2. Извлекаем MAC-адрес именно этого адаптера
    target_mac = best_interface.MACAddress.lower() if best_interface.MACAddress else None
    
    # 3. Извлекаем шлюз именно этого адаптера
    target_gateway = best_interface.DefaultIPGateway[0] if best_interface.DefaultIPGateway else None

    return target_ip, target_mac, target_gateway
################################### Kонфигурация логирования ########################################
class LoggerAdapter_ex(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        base_extra = self.extra if self.extra is not None else {}
        passed_extra = kwargs.get("extra", {})
        kwargs["extra"] = {**base_extra, **passed_extra}
        return msg, kwargs
def setup_log():
    logfile = get_app_path(LOG_FILE)

    root_logger = logging.getLogger()

    # Устанавливаем уровень логирования
    log_level_name = LOG_LEVEL_DEF
    config_file = Path(get_app_path(CONFIG_FILE))
    if config_file.exists():
        try:
            with config_file.open('r', encoding='utf-8') as f:
                log_level_name = json.load(f).get("log_level", LOG_LEVEL_DEF)
        except (json.JSONDecodeError, KeyError, OSError):
            pass 
    if log_level_name not in logging.getLevelNamesMapping():
        log_level_name = LOG_LEVEL_DEF
    root_logger.setLevel(getattr(logging, log_level_name))

    root_logger.handlers.clear()

    rotation_handler = RotatingFileHandler(
        logfile, 
        maxBytes=LOG_FILE_MAX_BYTES, 
        backupCount=LOG_BACKUP_COUNT, 
        encoding='utf-8'
    )

    formatter = logging.Formatter(LOG_FORMAT)
    rotation_handler.setFormatter(formatter)
    root_logger.addHandler(rotation_handler)

    # Глушим шумные библиотеки

    for lib_name in LOG_NOISY_LIBRARES:
        logging.getLogger(lib_name).setLevel(logging.INFO)

    raw_logger = logging.getLogger(APP_NAME)
    logger_adapter = LoggerAdapter_ex(raw_logger, {'space': ''})
    
    return logger_adapter

log = setup_log()

# Конфиг используют окно настроек и поток трея.
CONFIG_LOCK = threading.RLock()


def refresh_device_name(config_file, client, mac, on_update=None, close_client=False):
    """Получает имя устройства и сохраняет его в конфигурацию в фоне."""
    def worker():
        try:
            response = client.request('GET', '/rci/show/ip/hotspot/host', timeout=5)
            response.raise_for_status()
            hosts = response.json()
            if not isinstance(hosts, list):
                raise ValueError('Неожиданный формат списка устройств')
            host = next((item for item in hosts if isinstance(item, dict)
                         and str(item.get('mac', '')).strip().lower() == mac.strip().lower()), None)
            name = (host.get('name') or host.get('hostname')) if host else None
            if not isinstance(name, str) or not name.strip():
                return
            with CONFIG_LOCK:
                with open(config_file, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                config['device_name'] = name.strip()
                with open(config_file, 'w', encoding='utf-8') as f:
                    json.dump(config, f, indent=4, ensure_ascii=False)
            if on_update:
                on_update()
        except (requests.exceptions.RequestException, ValueError, OSError) as exc:
            log.warning("Не удалось обновить имя устройства: %s", exc)
        finally:
            if close_client:
                client.session.close()

    threading.Thread(target=worker, daemon=True).start()


################################ Основной класс приложения и функции для работы с конфигурацией ################################

DEF_GEOMETRY = "1000x600+100+100"


def add_entry_context_menu(entry):
    """Контекстное меню редактирования для одного текстового поля."""
    menu = tk.Menu(entry, tearoff=False)

    def is_editable():
        return not (entry.instate(('disabled',)) or entry.instate(('readonly',)))

    def copy_selection(cut=False):
        if not entry.selection_present():
            return
        first, last = entry.index(tk.SEL_FIRST), entry.index(tk.SEL_LAST)
        # Стандартное копирование Tk в маскированных полях копирует маску.
        text = entry.tk.call('string', 'range', entry.get(), first, last - 1)
        try:
            entry.clipboard_clear()
            entry.clipboard_append(text)
        except tk.TclError:
            return
        if cut and is_editable():
            entry.delete(first, last)

    def paste():
        if not is_editable():
            return
        try:
            text = entry.clipboard_get()
        except tk.TclError:
            return
        if entry.selection_present():
            first = entry.index(tk.SEL_FIRST)
            entry.delete(tk.SEL_FIRST, tk.SEL_LAST)
            entry.icursor(first)
        entry.insert(tk.INSERT, text)

    menu.add_command(label="Вырезать", command=lambda: copy_selection(cut=True))
    menu.add_command(label="Копировать", command=copy_selection)
    menu.add_command(label="Вставить", command=paste)

    def show_menu(event):
        entry.focus_set()
        selected = entry.selection_present()
        editable = is_editable()
        try:
            entry.clipboard_get()
            has_clipboard_text = True
        except tk.TclError:
            has_clipboard_text = False
        menu.entryconfig(0, state=tk.NORMAL if selected and editable else tk.DISABLED)
        menu.entryconfig(1, state=tk.NORMAL if selected and not entry.instate(('disabled',)) else tk.DISABLED)
        menu.entryconfig(2, state=tk.NORMAL if editable and has_clipboard_text else tk.DISABLED)
        menu.tk_popup(event.x_root, event.y_root)
        return 'break'

    entry.bind('<Button-3>', show_menu, add='+')
    return menu


class SettingsGUI:
    def __init__(self, root, config_file=CONFIG_FILE, on_device_name=None):


        
        self.root = root
        self.on_device_name = on_device_name
        self.root.title(f"{APP_NAME_LONG} - Настройки")
        self.root.resizable(True, True)
        self.load_window_settings()

        # Устанавливаем иконку приложения
        try:
            icon = Image.open(get_data_path(APP_ICON_DIR, APP_ICON))
            self.app_icon = ImageTk.PhotoImage(icon.resize((64, 64)))
            self.root.iconphoto(True, self.app_icon)
        except Exception as e:
            log.error("Load app Icon error: %s", e)

        self.is_request_fetching = False
        self._router_client = None
        self._router_client_key = None
 
        # Флаги для отслеживания несохраненных изменений
        self.has_unsaved_changes = {}     

        self.config_file = config_file
        self.switches: list[dict[str, Any]] = []      
        self.config = self.load_config()
        self.router_username = self.config.get("router_username", "")
        self._pending_password = None
        self._pending_password_key = None
        self.router_auth_method = self.config.get("router_auth_method", "password")
        self._pending_token = None
        self._pending_token_url = None
        
        # Синхронизируем статус автозагрузки в конфиге с реальным состоянием в реестре
        if self.config["autorun"]!= is_autorun_enabled():
            self.config["autorun"]= not self.config["autorun"]
      
        self.setup_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
    
    def load_config(self):
        """Загружает конфигурацию из файла"""
        # Пробуем получить адрес роутера и mac и IP сетевой карты из активного сетевого интерфейса
        self.curr_dev_ip, mac, gateway = get_current_interface_details()

        if os.path.exists(self.config_file):
            try:
                with CONFIG_LOCK, open(self.config_file, 'r', encoding='utf-8') as f:
                    config_json=json.load(f)
                self.switches = copy.deepcopy(config_json.get("switches", []))
                self.mark_changed(value=False)
                if config_json.get("device_mac") != mac and mac is not None:
                    if  messagebox.askyesno("Внимание", "MAC-адрес в конфигурации не совпадает с текущим MAC-адресом активного сетевого интерфейса. \n"\
                            f"Хотите обновить MAC-адрес в конфигурации на текущий {mac}? \n"):
                        config_json["device_mac"] = mac
                return config_json
            except Exception as e:
                messagebox.showerror("Ошибка", f"Не удалось загрузить конфигурацию: {e}")
                self.sb.set_error("Ошибка загрузки конфигурации. Проверьте файл config.json")
                return {}
        else:
            # Если конфиг не найден, создаем пример с данными из первого активного интерфейса            
            self.switches=[
                    {
                        "id": "Policy0",
                        "name": "Policy0"
                    },
                    {
                        "id": "Policy1",
                        "name": "Policy1"
                    },
                    {
                        "id": "Policy2",
                        "name": "Policy2"
                    }
                ]

            self.mark_changed()            
            return {
                "router_url": f"http://{gateway}" if gateway else "http://192.168.1.1",
                "device_mac": mac if mac else "00:11:22:33:44:55",
                "last_switch": None,
                "ip_check_interval": 60,
                "autorun": False,
                "switches": [],
            }            
    
    def load_window_settings(self):
        self.REG_PATH = get_instance_registry_path()       
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.REG_PATH) as key:
                maximized, _ = winreg.QueryValueEx(key, "Maximized")
                geometry_str, _ = winreg.QueryValueEx(key, "Geometry")
                self.root.geometry(geometry_str)
                if maximized == 1:
                    self.root.state("zoomed")
        except FileNotFoundError:
            # Если настроек еще нет, задаем дефолтные размеры
            self.root.geometry(DEF_GEOMETRY)
 
    def save_config(self):
        """Сохраняет конфигурацию в файл"""
        try:
            with CONFIG_LOCK:
                if os.path.exists(self.config_file):
                    with open(self.config_file, 'r', encoding='utf-8') as f:
                        previous = json.load(f)
                else:
                    previous = {}
                self.device_changed = (
                    previous.get('device_mac', '').strip().lower() != self.config.get('device_mac', '').strip().lower()
                    or previous.get('router_url', '').strip().rstrip('/').lower() != self.config.get('router_url', '').strip().rstrip('/').lower()
                )
                if self.device_changed:
                    self.config.pop('device_name', None)
                elif 'device_name' in previous:
                    self.config['device_name'] = previous['device_name']
                if 'last_switch' in previous:
                    self.config['last_switch'] = previous['last_switch']
                with open(self.config_file, 'w', encoding='utf-8') as f:
                    json.dump(self.config, f, indent=4, ensure_ascii=False)
            self.mark_changed(value=False)
            self.root.conf_has_changes = True
            messagebox.showinfo("Успех", "Конфигурация сохранена успешно!")
            return True
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось сохранить конфигурацию: {e}")
            return False
    
    def setup_ui(self):
        """Создает интерфейс"""

        # Создаем тетради (tabs)
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        
        # Вкладка 1: Основные параметры
        self.setup_general_tab(notebook)

        self.setup_switches_tab(notebook) 

        # Кнопки внизу
        button_frame = ttk.Frame(self.root)
        button_frame.pack(fill=tk.X, padx=10, pady=10)
        
        save_icon_image = Image.open(get_data_path(APP_ICON_DIR, "icon-save.png"))
        self.save_icon = ImageTk.PhotoImage(save_icon_image.resize((16, 16)))         
        self.save_btn = ttk.Button(button_frame, text="Сохранить", image=self.save_icon, compound=tk.LEFT, command=self.on_save,                          
                                   state=tk.NORMAL if any(self.has_unsaved_changes.values()) else tk.DISABLED)
        self.save_btn.pack(side=tk.LEFT, padx=5)

        close_icon_image = Image.open(get_data_path(APP_ICON_DIR, "icon-close.png"))
        self.close_icon = ImageTk.PhotoImage(close_icon_image.resize((16, 16)))               
        close_btn = ttk.Button(button_frame, text="Закрыть", image=self.close_icon, compound=tk.LEFT, command=self.on_closing)
        close_btn.pack(side=tk.LEFT, padx=5)

        # Статус-бар для уведомлений
        # Общий контейнер для статус-бара (заменяет старое размещение на дне окна)
        statusbar_frame = tk.Frame(self.root)
        statusbar_frame.pack(side=tk.BOTTOM, fill=tk.X)
        self.notification_label = tk.Label(
            statusbar_frame, 
            text="Ожидание подключения...", 
            fg="grey", 
            font=("Arial", 10),
            anchor="w"
        )
        self.notification_label.pack(side=tk.LEFT, fill=tk.X, expand=True) 
        self.sb = SB(self.notification_label) 
        # Правый лейбл для отображения текущего IP-адреса активного сетевого интерфейса 
        self.right_label = tk.Label(
            statusbar_frame, 
            text=f"IP: {self.curr_dev_ip if self.curr_dev_ip else 'N/A'}", 
            fg="grey", 
            font=("Arial", 10),
            anchor="e"
        )
        self.right_label.pack(side=tk.RIGHT, padx=5)
        ToolTip(self.right_label, "Текущий IP-адрес активного сетевого интерфейса \n Кликните для обновления", posY=-40, posX=-180)
        def update_ip_status(event):
            self.right_label.config(text="Обновление...")
            self.curr_dev_ip, mac, gateway = get_current_interface_details()
            new_text = f"IP: {self.curr_dev_ip if self.curr_dev_ip else 'N/A'}"
            self.right_label.config(text=new_text)
        
        # Привязываем вложенную функцию к событию клика
        self.right_label.bind("<Button-1>", update_ip_status)        

#================== GENERAL TAB ===============================    
    def setup_general_tab(self, notebook):
        """Создает вкладку с основными параметрами"""
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Основные параметры")

        def validate_router_url(event=None):
            """Проверяет корректность адреса и порта роутера."""
            url = self.router_url_entry.get().strip()
            if not url:
                _mark_invalid(self.router_url_entry, True)
                return False

            try:
                normalize_url(url)
            except ValueError as exc:
                _mark_invalid(self.router_url_entry, True)
                messagebox.showerror("Ошибка ввода", str(exc))
                return False
            _mark_invalid(self.router_url_entry, False)
            self.mark_changed("router_url", widget_or_var=self.router_url_entry)
            return True

        # Router URL
        ttk.Label(frame, text="URL Роутера:", font=("Arial", 10)).grid(row=0, column=0, sticky=tk.W, padx=10, pady=10)
        address_frame = ttk.Frame(frame)
        address_frame.grid(row=0, column=1, sticky=tk.W, padx=10, pady=10)
        self.router_url_var = tk.StringVar(value=self.config.get("router_url", "http://192.168.1.1"))
        self.router_url_entry = ttk.Entry(address_frame, width=30, textvariable=self.router_url_var)
        add_entry_context_menu(self.router_url_entry)
        self.router_url_entry.pack(side=tk.LEFT)
        self.router_url_entry.bind("<FocusOut>", validate_router_url)
        ToolTip(self.router_url_entry,
                " Если порт не указан: требуется авторизация.  \n Если порт указан (в том числе :80 или :443): доступ к rci без авторизации. ")
        self.auth_button = ttk.Button(address_frame, text="Авторизация", command=self.open_auth_dialog)

        def address_changed(*_):
            try:
                show_auth = uses_auth(self.router_url_var.get())
            except ValueError:
                show_auth = False
            if show_auth:
                self.auth_button.pack(side=tk.LEFT, padx=(6, 0))
            else:
                self.auth_button.pack_forget()
            self.mark_changed("router_url", widget_or_var=self.router_url_entry)

        self.router_url_var.trace_add("write", address_changed)
        address_changed()


        def validate_mac_address(event=None):
            """
            Проверяет и исправляет MAC-адрес к формату xx:xx:xx:xx:xx:xx
            Возвращает True, если ввод корректен (или пуст, если поле необязательно),
            иначе False и выдаёт ошибку.
            """
            mac_raw = self.device_mac_entry.get().strip()
            
            if mac_raw == "":
                _mark_invalid(self.device_mac_entry, False)
                return False  
            
            # Удаляем любые разделители (двоеточия, дефисы, точки и т.п.) и переводим в верхний регистр
            mac_clean = re.sub(r'[-:.\s]', '', mac_raw).lower()
            
            # Проверяем: ровно 12 символов и все они HEX
            if len(mac_clean) == 12 and re.match(r'^[0-9a-f]{12}$', mac_clean):
                # Форматируем с двоеточиями каждые 2 символа
                formatted_mac = ':'.join(mac_clean[i:i+2] for i in range(0, 12, 2))
                # Если текущее значение в поле не совпадает с отформатированным — заменяем
                if mac_raw != formatted_mac:
                    self.device_mac_entry.delete(0, tk.END)
                    self.device_mac_entry.insert(0, formatted_mac)
                    self.mark_changed("device_mac", widget_or_var=self.device_mac_entry)
                _mark_invalid(self.device_mac_entry, False)
                self.mark_changed("device_mac", widget_or_var=self.device_mac_entry)
                return True
            else:
                # Некорректный MAC
                _mark_invalid(self.device_mac_entry, True)
                messagebox.showerror(
                    "Ошибка ввода",
                    "MAC-адрес должен содержать 12 шестнадцатеричных цифр (0-9, a-f).\n"
                    "Поддерживаются форматы: 001122334455, 00:11:22:33:44:55, 00-11-22-33-44-55.\n"
                    "Будет автоматически приведён к виду 00:11:22:33:44:55."
                )
                self.device_mac_entry.focus_set()
                return False

        def _mark_invalid(entry_widget, is_invalid):
            """Визуальная подсветка ошибки (меняет цвет текста)."""
            if is_invalid:
                entry_widget.config(foreground='red')
            else:
                entry_widget.config(foreground='black')


        # Device MAC
        ttk.Label(frame, text="MAC адрес устройства:", font=("Arial", 10)).grid(row=1, column=0, sticky=tk.W, padx=10, pady=10)
        self.device_mac_entry = ttk.Entry(frame, width=30)
        add_entry_context_menu(self.device_mac_entry)
        self.device_mac_entry.insert(0, self.config.get("device_mac", "00:11:22:33:44:55"))
        self.device_mac_entry.grid(row=1, column=1, sticky=tk.W, padx=10, pady=10)
        self.device_mac_entry.bind("<FocusOut>", validate_mac_address)
        
        frame.columnconfigure(1, weight=1)

        # Check interval
        ttk.Label(frame, text="Интервал опроса API роутера (сек):", font=("Arial", 10)).grid(row=2, column=0, sticky=tk.W, padx=10, pady=10)
        self.check_interval_var = tk.IntVar(value=self.config.get("check_interval", 2))
        check_interval_spin = ttk.Spinbox(frame, width=5, from_=1, to=60, textvariable=self.check_interval_var)
        check_interval_spin.grid(row=2, column=1, sticky=tk.W, padx=10, pady=10)
        self.check_interval_var.trace_add("write", lambda *_: self.mark_changed("check_interval", widget_or_var=self.check_interval_var))

        # Command timeout
        ttk.Label(frame, text="Таймаут ответа роутера (сек):", font=("Arial", 10)).grid(row=3, column=0, sticky=tk.W, padx=10, pady=10)
        self.command_timeout_var = tk.IntVar(value=self.config.get("command_timeout", 5))
        command_timeout_spin = ttk.Spinbox(frame, width=5, from_=1, to=30, textvariable=self.command_timeout_var)
        command_timeout_spin.grid(row=3, column=1, sticky=tk.W, padx=10, pady=10)
        self.command_timeout_var.trace_add("write", lambda *_: self.mark_changed("command_timeout", widget_or_var=self.command_timeout_var))

        # Autorun checkbox
        self.autorun_var = tk.BooleanVar(value=self.config.get("autorun", False))
        autorun_check = ttk.Checkbutton(frame, text="Запускать при старте Windows", variable=self.autorun_var, command=self.toggle_autorun)
        autorun_check.grid(row=5, column=0, columnspan=2, sticky=tk.W, padx=10, pady=10) 

        # IP Monitor
        frame_ip_mon = ttk.Labelframe(frame, text=" IP Монитор ", labelanchor="n")
        frame_ip_mon.grid(row=6, column=0, columnspan=2, sticky=tk.W, padx=10, pady=10) 
        self.autorun_ip_mon = tk.BooleanVar(value=self.config.get("autorun_ip_mon", False))
        autorun_ip_mon_check = ttk.Checkbutton(frame_ip_mon, text="Запускать при старте", variable=self.autorun_ip_mon, command=lambda: self.mark_changed("autorun_ip_mon", widget_or_var=self.autorun_ip_mon))
        autorun_ip_mon_check.pack(side= tk.LEFT, pady=5, padx=5) 
        ttk.Separator(frame_ip_mon, orient='vertical').pack(side= tk.LEFT, fill='y', padx=5)
        ttk.Label(frame_ip_mon, text="Интервал опроса (сек):", font=("Arial", 10)).pack(side= tk.LEFT, pady=5, padx=5) 
        self.ip_check_interval_var = tk.IntVar(value=self.config.get("ip_check_interval", 60))
        self.ip_check_interval_spin = ttk.Spinbox(frame_ip_mon, width=5, from_=1, to=300, textvariable=self.ip_check_interval_var)
        self.ip_check_interval_spin.pack(side= tk.LEFT, pady=5, padx=5)
        self.ip_check_interval_var.trace_add("write", lambda *_: self.mark_changed("ip_check_interval", widget_or_var=self.ip_check_interval_var))
        ToolTip(self.ip_check_interval_spin, 
                " Рекомендуется устанавливать интервал не меньше 30 секунд,чтобы избежать \n"\
                " возможных блокировок со стороны провайдера при частых запросах. \n"\
                " Настройка не применится автоматически если монитор уже запущен ", posY=-70, posX=-40)
                
        def change_log_level(event):
            # Получаем текстовое название уровня из combobox
            selected_level_name = logLevelComboBox.get()
            self.config["log_level"] = selected_level_name
            self.mark_changed("log_level")
            # Превращаем текст в числовой уровень (например, "DEBUG" -> 10)
            numeric_level = getattr(logging, selected_level_name)
            
            # Меняем уровень логгера
            log.setLevel(numeric_level)

        levels_mapping = logging.getLevelNamesMapping()
        if 'NOTSET' in levels_mapping:
            del levels_mapping['NOTSET']
        log_levels = sorted(levels_mapping.keys(), key=lambda name: levels_mapping[name])
        
        frame_log = ttk.LabelFrame(frame, text=" Уровень логирования ")
        frame_log.grid(row=7, column=0, columnspan=2, sticky=tk.W, padx=10, pady=10) 

        logLevelComboBox = ttk.Combobox(frame_log, values=log_levels, state="readonly")
        logLevelComboBox.pack(pady=10, padx=10, fill="x")
        current_level_name = logging.getLevelName(log.getEffectiveLevel())
        
        logLevelComboBox.set(current_level_name)
        logLevelComboBox.bind("<<ComboboxSelected>>", change_log_level)


#======================================= SWITCHES TAB ======================================    


    def setup_switches_tab(self, notebook):
        """Вторая вкладка: Dual Treeview + Редактирование имени в таблице + Перетаскивание слева"""
        # Создаем фрейм вкладки
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Переключатели политик")

        # Выделенный шрифт
        bold_font = tkfont.nametofont("TkDefaultFont").copy()
        bold_font.configure(weight="bold")

        # Сетка для всей вкладки
        frame.columnconfigure(0, weight=1)  # Левая таблица (Активные)
        frame.columnconfigure(1, weight=0)  # Кнопки (Фикс)
        frame.columnconfigure(2, weight=1)  # Правая таблица (Скрытые)
        frame.rowconfigure(0, weight=0)     # Заголовки (не растягиваются)
        frame.rowconfigure(1, weight=1)     # Строка с таблицами растягивается
        frame.rowconfigure(2, weight=0)     # 
        # Заголовки
        tk.Label(frame, text="Активные переключатели", font=("Arial", 10, "bold")).grid(row=0, column=0, pady=(10, 5), sticky="w", padx=(15, 5))
        tk.Label(frame, text="Скрытые / Отключенные", font=("Arial", 10, "bold")).grid(row=0, column=2, pady=(10, 5), sticky="w", padx=(5, 15))

        # --- ЛЕВАЯ СТОРОНА (Активные) с Treeview ---
        left_frame = ttk.Frame(frame)
        left_frame.grid(row=1, column=0, padx=(15, 5), pady=(5, 10), sticky="nsew")
        left_frame.columnconfigure(0, weight=1)
        left_frame.rowconfigure(0, weight=1)

        # Сохраняем ссылку на left_frame для редактирования ячеек
        self.left_frame = left_frame

        # Определяем колонки для активных переключателей
        columns_active = ("id", "name", "policy_description", "interface", "interface_description", "interface_link")
        self.active_treeview = ttk.Treeview(left_frame, columns=columns_active, show="tree headings", height=12)
        
        # Настраиваем колонки
        self.active_treeview.column("#0", width=0, stretch=False)
        self.active_treeview.column("id", anchor=tk.W, width=30)
        self.active_treeview.column("name", anchor=tk.W, width=100)
        self.active_treeview.column("policy_description", anchor=tk.W, width=120)
        self.active_treeview.column("interface", anchor=tk.W, width=80)
        self.active_treeview.column("interface_description", anchor=tk.W, width=100)
        self.active_treeview.column("interface_link", anchor=tk.CENTER, width=20)
        
        # Заголовки колонок
        self.active_treeview.heading("id", text="Policy ID")
        self.active_treeview.heading("name", text="Имя переключателя")
        self.active_treeview.heading("policy_description", text="Имя политики")
        self.active_treeview.heading("interface", text="Interface ID")
        self.active_treeview.heading("interface_description", text="Имя интерфейса")
        self.active_treeview.heading("interface_link", text="Link")

        self.active_treeview.grid(row=0, column=0, sticky="nsew")        

        # Текст серый (цвет #808080 или "gray")
        self.active_treeview.tag_configure("unavailable", foreground="gray")
        # Текст жирный (семейство и размер шрифта подстроятся автоматически)
        self.active_treeview.tag_configure("new", font=bold_font)
        
        # Скроллбар для активных
        left_scroll = ttk.Scrollbar(left_frame, orient="vertical", command=self.active_treeview.yview)
        self.active_treeview.configure(yscrollcommand=left_scroll.set)
        left_scroll.grid(row=0, column=1, sticky="ns")
        
        # Привязываем двойной клик для редактирования имени
        self.active_treeview.bind("<Double-1>", self.on_active_cell_double_click)

        # --- ЦЕНТР (Кнопки перемещения) ---
        btn_frame = tk.Frame(frame)
        btn_frame.grid(row=1, column=1, padx=5, pady=10, sticky="ns")

        tk.Button(btn_frame, text=">", width=5, command=self.move_to_hidden).pack(pady=5)
        tk.Button(btn_frame, text="<", width=5, command=self.move_to_active).pack(pady=5)
        tk.Button(btn_frame, text=">>", width=5, command=self.move_all_to_hidden).pack(pady=5)
        tk.Button(btn_frame, text="<<", width=5, command=self.move_all_to_active).pack(pady=5)
        
        # Разделитель
        ttk.Separator(btn_frame, orient='horizontal').pack(fill='x', pady=10)
        
        # Кнопки для перемещения элемента в левой панели
        tk.Button(btn_frame, text="↑", width=5, command=self.move_active_up).pack(pady=5)
        tk.Button(btn_frame, text="↓", width=5, command=self.move_active_down).pack(pady=5)

        self.update_btn = tk.Button(btn_frame, text="⟳", width=5, command=self.update_data_from_router)
        self.update_btn.pack(side=tk.BOTTOM, pady=5)
        ToolTip(self.update_btn, "Обновить данные из роутера", posY=-40, posX=-20)

        # --- ПРАВАЯ СТОРОНА (Скрытые) с Treeview ---
        right_frame = ttk.Frame(frame)
        right_frame.grid(row=1, column=2, padx=(5, 15), pady=(5, 10), sticky="nsew")
        right_frame.columnconfigure(0, weight=1)
        right_frame.rowconfigure(0, weight=1)

        columns_hidden = ("id", "name")
        self.hidden_treeview = ttk.Treeview(right_frame, columns=columns_hidden, show="tree headings", height=12)
        
        # Настраиваем колонки
        self.hidden_treeview.column("#0", width=0, stretch=False)
        self.hidden_treeview.column("id", anchor=tk.W, width=30)
        self.hidden_treeview.column("name", anchor=tk.W, width=150)
        
        # Заголовки колонок
        self.hidden_treeview.heading("id", text="Policy ID")
        self.hidden_treeview.heading("name", text="Имя переключателя")
        
        self.hidden_treeview.grid(row=0, column=0, sticky="nsew")

        # Текст серый (цвет #808080 или "gray")
        self.hidden_treeview.tag_configure("unavailable", foreground="gray")
        # Текст жирный (семейство и размер шрифта подстроятся автоматически)
        self.hidden_treeview.tag_configure("new", font=bold_font)
        
        # Скроллбар для скрытых
        right_scroll = ttk.Scrollbar(right_frame, orient="vertical", command=self.hidden_treeview.yview)
        self.hidden_treeview.configure(yscrollcommand=right_scroll.set)
        right_scroll.grid(row=0, column=1, sticky="ns")

        # Напоминалка для пользователя
        self.info_label = ttk.Label(frame, text="Двойной клик в поле имени переключателя - для редактирования, двойной клик остальных полей копирует их содержимое в поле имени переключателя", font=("Arial", 8))
        self.info_label.grid(row=2, column=0, sticky=tk.W, padx=(15, 5), pady=(0, 10))

        # Переменные для DND и маппинга
        self.active_treeview_map: list[int] = []
        self.hidden_treeview_map: list[int] = []
        self.edit_entry = None
        self.edit_entry_item = None
        self.edit_entry_original_name = None
        self.update_data_from_router(refresh_name=False)  # Изначальная загрузка данных из роутера при создании вкладки
        self.refresh_switches_tab()


#====================== SWITCHES TAB FUNCTIONS ===================================

    def move_to_hidden(self):
        """Переместить выбранные элементы из Активных в Скрытые (enabled = False)"""
        selection = self.active_treeview.selection()
        if not selection:
            return

        moved_ids = []

        # 1. Циклом проходим по всем выделенным строкам
        for item_id in selection:
            row_values = self.active_treeview.item(item_id)["values"]
            if row_values:
                # Из первой колонки values (индекс 0) забираем ID свитча
                switch_id = row_values[0]
                moved_ids.append(switch_id)

                # 2. Ищем этот свитч в общей структуре и выключаем его
                for switch in self.switches:
                    if switch["id"] == switch_id:
                        switch["enabled"] = False
                        break

        # 3. Обновляем интерфейс
        self.finalize_tab_2_move()

        # 4. Восстанавливаем выделение в целевом дереве скрытых элементов
        if moved_ids:
            # Используем обычное множество строк для быстрого поиска
            targets = set(moved_ids)
            rows_to_select = []

            for row_id in self.hidden_treeview.get_children():
                hidden_values = self.hidden_treeview.item(row_id)["values"]
                if hidden_values and hidden_values[0] in targets:
                    rows_to_select.append(row_id)

            if rows_to_select:
                self.hidden_treeview.selection_set(rows_to_select)
                self.hidden_treeview.focus(rows_to_select[0]) 
                self.hidden_treeview.see(rows_to_select[0]) 

    def move_to_active(self):
        """Переместить выбранные элементы из Скрытых в Активные с сохранением позиции вставки"""
        hidden_selection = self.hidden_treeview.selection()
        if not hidden_selection:
            return

        # 1. Определяем целевой свитч в левой таблице для вставки
        target_switch = None
        active_selection = self.active_treeview.selection()
        
        if active_selection:
            active_values = self.active_treeview.item(active_selection[0])["values"]
            if active_values:
                active_id = active_values[0]
                for switch in self.switches:
                    if switch["id"] == active_id:
                        target_switch = switch
                        break

        # 2. Собираем объекты свитчей, которые нужно переместить, и включаем их
        switches_to_move = []
        moved_ids = []
        
        for item_id in hidden_selection:
            hidden_values = self.hidden_treeview.item(item_id)["values"]
            if hidden_values:
                hidden_id = hidden_values[0]
                moved_ids.append(hidden_id)
                
                for switch in self.switches:
                    if switch["id"] == hidden_id:
                        switch["enabled"] = True
                        switches_to_move.append(switch)
                        break

        # 3. Перестраиваем список self.switches
        if switches_to_move:
            # Удаляем перемещаемые элементы со своих старых мест
            for sw in switches_to_move:
                self.switches.remove(sw)
            
            # Определяем новый индекс для вставки
            if target_switch and target_switch in self.switches:
                insert_idx = self.switches.index(target_switch)
            else:
                insert_idx = len(self.switches)
            
            # Вставляем всю пачку элементов один за другим
            for sw in reversed(switches_to_move):
                self.switches.insert(insert_idx, sw)

        # 4. Обновляем интерфейс
        self.finalize_tab_2_move()

        # 5. Возвращаем множественное выделение в активном дереве
        if moved_ids:
            targets = set(moved_ids)
            rows_to_select = []

            for row_id in self.active_treeview.get_children():
                active_values = self.active_treeview.item(row_id)["values"]
                if active_values and active_values[0] in targets:
                    rows_to_select.append(row_id)

            if rows_to_select:
                self.active_treeview.selection_set(rows_to_select) 
                self.active_treeview.focus(rows_to_select[0])
                self.active_treeview.see(rows_to_select[0]) 

    def move_all_to_hidden(self):
        """Скрыть вообще все элементы"""
        for real_index in self.active_treeview_map:
            self.switches[real_index]["enabled"] = False
        self.finalize_tab_2_move()
        # Выделяем первый элемент в скрытых
        hidden_items = self.hidden_treeview.get_children()
        if hidden_items:
            self.hidden_treeview.selection_set(hidden_items[0])
            self.hidden_treeview.focus(hidden_items[0])
            self.hidden_treeview.see(hidden_items[0])

    def move_all_to_active(self):
        """Показать вообще все элементы"""
        for real_index in self.hidden_treeview_map:
            self.switches[real_index]["enabled"] = True
        self.finalize_tab_2_move()
        # Выделяем первый элемент в активных
        active_items = self.active_treeview.get_children()
        if active_items:
            self.active_treeview.selection_set(active_items[0])

    def finalize_tab_2_move(self):
        """Вспомогательный метод для фиксации изменений на вкладке 2"""
        self.mark_changed("switches")
        self.refresh_switches_tab()


    def move_active_up(self):
        """Переместить выбранный элемент в левой панели вверх"""
        selection = self.active_treeview.selection()
        if not selection:
            return
        
        item_id = selection[0]
        active_items = self.active_treeview.get_children()
        
        try:
            idx = active_items.index(item_id)
            if idx > 0:  # Если не первый элемент
                # Получаем реальные индексы в switches
                real_idx = self.active_treeview_map[idx]
                real_prev_idx = self.active_treeview_map[idx - 1]
                
                # Меняем местами в основном списке
                self.switches[real_idx], self.switches[real_prev_idx] = \
                    self.switches[real_prev_idx], self.switches[real_idx]
                
                self.mark_changed("switches")
                self._refresh_active_treeview()
                
                # Выделяем тот же элемент (который теперь выше)
                new_active_items = self.active_treeview.get_children()
                if idx - 1 < len(new_active_items):
                    self.active_treeview.selection_set(new_active_items[idx - 1])
        except (ValueError, IndexError):
            pass

    def move_active_down(self):
        """Переместить выбранный элемент в левой панели вниз"""
        selection = self.active_treeview.selection()
        if not selection:
            return
        
        item_id = selection[0]
        active_items = self.active_treeview.get_children()
        
        try:
            idx = active_items.index(item_id)
            if idx < len(active_items) - 1:  # Если не последний элемент
                # Получаем реальные индексы в switches
                real_idx = self.active_treeview_map[idx]
                real_next_idx = self.active_treeview_map[idx + 1]
                
                # Меняем местами в основном списке
                self.switches[real_idx], self.switches[real_next_idx] = \
                    self.switches[real_next_idx], self.switches[real_idx]
                
                self.mark_changed("switches")
                self._refresh_active_treeview()
                
                # Выделяем тот же элемент (который теперь ниже)
                new_active_items = self.active_treeview.get_children()
                if idx + 1 < len(new_active_items):
                    self.active_treeview.selection_set(new_active_items[idx + 1])
        except (ValueError, IndexError):
            pass

    def refresh_switches_tab(self):
        """Обновление интерфейса вкладки переключателей с учетом порядка и фильтрации"""
        # Обновляем обе части таблицы
        self._refresh_active_treeview()
        self._refresh_hidden_treeview()

    def _refresh_active_treeview(self):
        """Обновляет только активные элементы в левой таблице (быстрое обновление)"""
        # Очищаем таблицу
        for item in self.active_treeview.get_children():
            self.active_treeview.delete(item)
        
        self.active_treeview_map = []

        for real_index, switch in enumerate(self.switches):
            if switch.get("enabled", True):
                policy_data = switch.get("policy_data", {})
                policy_enabled = policy_data.get('policy_enabled', False)
                tag = ("unavailable",) if policy_data=={} else ("new",) if switch.get("new", False) else ()
                # Сокращаем interface_link до одного символа
                interface_link = policy_data.get('interface_link', '')
                if interface_link and policy_enabled:
                    interface_link = "U" if interface_link == 'up' else "D" if interface_link == 'down' else "?"
                else:
                    interface_link = '-'
                
                values = (
                    switch['id'],
                    switch.get('name', switch['id']),
                    policy_data.get('policy_description', ''),
                    policy_data.get('interface_name', '') if policy_enabled else '-',
                    policy_data.get('interface_description', '') if policy_enabled else '-',
                    interface_link
                )
                self.active_treeview.insert('', 'end', values=values, tags=tag)
                self.active_treeview_map.append(real_index)

    def _refresh_hidden_treeview(self):
        """Обновляет только скрытые элементы в правой таблице"""
        # Очищаем таблицу
        for item in self.hidden_treeview.get_children():
            self.hidden_treeview.delete(item)
        
        self.hidden_treeview_map = []

        for real_index, switch in enumerate(self.switches):
            if not switch.get("enabled", True):
                policy_data = switch.get("policy_data", {})
                tag = ("unavailable",) if policy_data=={} else ("new",) if switch.get("new", False) else ()
                hidden_values = (switch['id'], switch.get('name', 'Без имени'))
                self.hidden_treeview.insert('', 'end', values=hidden_values, tags=tag)
                self.hidden_treeview_map.append(real_index)

    def on_active_cell_double_click(self, event):
        """Редактирование ячейки 'name' при двойном клике"""
        item = self.active_treeview.identify('item', event.x, event.y)
        column = self.active_treeview.identify_column(event.x)
        
        # Редактируем только колонку 'name' (индекс 2: #0=tree, #1=id, #2=name)
        if item and column in ['#1','#2','#3','#4','#5']:
            active_items = self.active_treeview.get_children()
            try:
                idx = active_items.index(item)
                if idx < len(self.active_treeview_map):
                    real_idx = self.active_treeview_map[idx]
                    if  column == '#2':
                        self.start_edit_name(item, real_idx)
                    else:
                        self.copy_item_value_to_name(item, column.replace('#', ''), real_idx)
            except ValueError:
                pass
    
    def copy_item_value_to_name (self, treeview_item, column, real_idx):
        current_values = self.active_treeview.item(treeview_item, 'values')
        if 0 <= int(column) < len(current_values):
            new_name = current_values[int(column)-1]
            # Обновляем имя элемента
            dialog = MessageBox_Chkbox(
                self.root, "Подтверждение", f"Вы уверены, что хотите изменить имя переключателя на '{new_name}'?\n Это перезапишет текущее имя переключателя.", 
                f"""  Скопировать все элементы из колонки \n  "{self.active_treeview.heading(f'#{column}', 'text')}" в имена переключателей?"""
            )
            if dialog.result_ok:
                if dialog.checkbox_value.get():
                    column_values = [
                    self.active_treeview.item(row_id)["values"][int(column)-1] for row_id in self.active_treeview.get_children()
                    ]
                    for idx, value in enumerate(column_values):
                        if idx < len(self.active_treeview_map):
                            real_idx = self.active_treeview_map[idx]
                            self.switches[real_idx]["name"] = value
                else:
                    self.switches[real_idx]["name"] = new_name
                self.mark_changed("switches")
                self._refresh_active_treeview()
        return
    def start_edit_name(self, treeview_item, real_idx):
        """Начинает редактирование имени для элемента"""
        # Закрываем предыдущее редактирование если было
        if self.edit_entry:
            self.end_edit_name(save=True)
        
        # Получаем текущее значение
        current_values = self.active_treeview.item(treeview_item, 'values')
        current_name = current_values[1] if len(current_values) > 1 else ""
        
        # Получаем координаты ячейки в координатах Treeview
        bbox = self.active_treeview.bbox(treeview_item, '#2')
        if bbox is None:
            return
        
        x, y, width, height = bbox
        
        # Создаем Entry как дочерний элемент основного окна (self.root)
        # это обеспечит правильное отображение поверх Treeview
        self.edit_entry = tk.Entry(self.root, relief=tk.SOLID, borderwidth=1)
        self.edit_entry.insert(0, current_name)
        self.edit_entry.select_range(0, tk.END)
        
        # Вычисляем абсолютные координаты в окне
        treeview_rootx = self.active_treeview.winfo_rootx()
        treeview_rooty = self.active_treeview.winfo_rooty()
        root_x = self.root.winfo_rootx()
        root_y = self.root.winfo_rooty()
        
        entry_x = treeview_rootx + int(x) - root_x
        entry_y = treeview_rooty + int(y) - root_y
        
        # Позиционируем Entry поверх ячейки (place в координатах root)
        self.edit_entry.place(x=entry_x, y=entry_y, width=int(width), height=int(height))
        self.edit_entry.lift()
        
        # Сохраняем информацию о редактируемом элементе и оригинальное значение
        self.edit_entry_item = (treeview_item, real_idx)
        self.edit_entry_original_name = current_name
        
        # Привязываем события
        self.edit_entry.bind('<Return>', lambda e: self.end_edit_name(save=True))
        self.edit_entry.bind('<Escape>', lambda e: self.end_edit_name(save=False))
        self.edit_entry.bind('<FocusOut>', lambda e: self.end_edit_name(save=True))
        
        self.edit_entry.focus()

    def end_edit_name(self, save=True):
        """Заканчивает редактирование имени"""
        if not self.edit_entry or not self.edit_entry_item:
            return
        
        treeview_item, real_idx = self.edit_entry_item
        
        if save:
            new_name = self.edit_entry.get().strip()
            # Сравниваем с оригинальным значением - только если оно изменилось
            if new_name and new_name != self.edit_entry_original_name:
                self.switches[real_idx]["name"] = new_name
                self.mark_changed("switches")
                self._refresh_active_treeview()
        
        self.edit_entry.place_forget()
        self.edit_entry.destroy()
        self.edit_entry = None
        self.edit_entry_item = None
        self.edit_entry_original_name = None

#=================================================================================

    # Изменили порядок: теперь key идет первым, а value по умолчанию True
    def mark_changed(self, key=None, value=True, widget_or_var=None):
        """Отмечает, что конфигурация или её отдельные поля были изменены."""

        # 1. Автоматический режим для виджетов
        if key and widget_or_var is not None:
            if isinstance(widget_or_var, tk.IntVar):
                # IntVar.get() вызывает ошибку, пока числовое поле пустое или некорректное.
                raw_value = str(self.root.tk.globalgetvar(str(widget_or_var))).strip()
                try:
                    new_value = int(raw_value)
                except ValueError:
                    new_value = raw_value
            elif isinstance(widget_or_var, tk.Variable):
                new_value = widget_or_var.get()
            elif hasattr(widget_or_var, 'get'):
                new_value = widget_or_var.get().strip()
            else:
                return

            defaults = {"check_interval": 2, "command_timeout": 5,
                        "ip_check_interval": 60, "autorun_ip_mon": False}
            self.has_unsaved_changes[key] = self.config.get(key, defaults.get(key)) != new_value

        # 2. Ручной режим (Передан ТОЛЬКО ключ: self.mark_changed("switches"))
        # Позиционный аргумент key перехватит строку, а value по умолчанию станет True
        elif key and widget_or_var is None:
            if key=="switches":
                switches=[
                            {
                                "id": item["id"], 
                                "name": item["name"],
                                "enabled": True 
                            } for item in self.switches if item.get("enabled", True)
                        ]

                self.has_unsaved_changes[key] = [item for item in self.config.get(key, []) if item.get("enabled", True)] != switches
            else:
                self.has_unsaved_changes[key] = value
        # 3. Полный сброс всех флагов (Вызывается как self.mark_changed(value=False) после сохранения)
        elif key is None and widget_or_var is None and not value:
            self.has_unsaved_changes.clear()
            
        # 4. Режим инициализации дефолтного конфига (Вызывается вообще без параметров: self.mark_changed())
        elif key is None and widget_or_var is None and value:
            self.has_unsaved_changes["init"] = True 

        # Универсальное управление состоянием кнопки сохранения
        if hasattr(self, 'save_btn'):
            is_dirty = any(self.has_unsaved_changes.values())
            self.save_btn.config(state=tk.NORMAL if is_dirty else tk.DISABLED)



    def toggle_autorun(self):
        """Переключает автозапуск Windows и обновляет состояние конфига."""
        if not is_onedir_build():
            messagebox.showerror(
                APP_NAME_LONG, 
                "Автозагрузка поддерживается только при установке приложения в папку (режим --onedir).", 
                parent=self.root
            )
            return        
        enabled = self.autorun_var.get()
        success, error_message = autorun(enable=enabled)
        if not success:
            messagebox.showerror("Ошибка автозапуска", error_message)
            self.autorun_var.set(not enabled)
            return
        self.mark_changed("autorun", widget_or_var=self.autorun_var)
       
    def _password_for(self, url, username):
        """Несохранённый пароль относится только к указанному адресу и пользователю."""
        try:
            key = (normalize_url(url), username.strip())
        except ValueError:
            return None
        return self._pending_password if key == self._pending_password_key else None

    def _token_for(self, url):
        try:
            key = normalize_url(url)
        except ValueError:
            return None
        return self._pending_token if key == self._pending_token_url else None

    def open_auth_dialog(self):
        url = self.router_url_entry.get().strip()
        try:
            if not uses_auth(url):
                raise ValueError("Уберите порт из адреса для работы с авторизацией")
        except ValueError as exc:
            self.sb.set_error(str(exc))
            return
        AuthDialog(self, url)

    def on_save(self):
        """Обработчик нажатия кнопки Сохранить"""
        numeric_values = {}
        for key, variable, minimum, maximum, title in (
            ("check_interval", self.check_interval_var, 1, 60, "Интервал опроса API роутера"),
            ("command_timeout", self.command_timeout_var, 1, 30, "Таймаут ответа роутера"),
            ("ip_check_interval", self.ip_check_interval_var, 1, 300, "Интервал опроса IP-монитора"),
        ):
            try:
                number = int(str(self.root.tk.globalgetvar(str(variable))).strip())
                if not minimum <= number <= maximum:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Ошибка ввода", f"{title}: введите целое число от {minimum} до {maximum}.")
                return False
            numeric_values[key] = number
        try:
            normalize_url(self.router_url_entry.get())
            username = self.router_username.strip()
            password = self._password_for(self.router_url_entry.get(), username)
            url = self.router_url_entry.get()
            token = self._token_for(url)
            if uses_auth(url) and self.router_auth_method == 'password':
                if self._pending_password and password is None:
                    raise ValueError("Пароль введён для другого адреса или имени. Откройте «Авторизация» и введите его заново.")
                if password:
                    save_password(url, username, password, registry_path=self.REG_PATH)
            if uses_auth(url) and self.router_auth_method == 'token':
                if self._pending_token and token is None:
                    raise ValueError("Токен введён для другого адреса. Откройте «Авторизация» и введите его заново.")
                if token:
                    save_token(url, token, registry_path=self.REG_PATH)
        except (ValueError, OSError) as exc:
            log.error("Не удалось сохранить параметры авторизации: %s", exc)
            messagebox.showerror("Ошибка сохранения авторизации", str(exc))
            return False
        self.config["router_username"] = username
        self.config["router_auth_method"] = self.router_auth_method
        # Обновляем конфиг из полей
        self.config["router_url"] = self.router_url_entry.get().strip()
        self.config["device_mac"] = self.device_mac_entry.get().strip()
        self.config["check_interval"] = numeric_values["check_interval"]
        self.config["command_timeout"] = numeric_values["command_timeout"]
        self.config["autorun"] = self.autorun_var.get()
        self.config["autorun_ip_mon"] = self.autorun_ip_mon.get()
        self.config["ip_check_interval"] = numeric_values["ip_check_interval"]
        self.config["switches"] = [
            {
                "id": item["id"], 
                "name": item["name"],
                "enabled": item.get("enabled", True) 
            } for item in self.switches
        ]
        if not self.save_config():
            return False
        if self.device_changed and self.config['device_mac']:
            try:
                client = KeeneticClient(url, username, password, logger=log, registry_path=self.REG_PATH,
                                        credential_type=self.router_auth_method, token=token)
                refresh_device_name(self.config_file, client, self.config['device_mac'],
                                    self.on_device_name, close_client=True)
            except ValueError as exc:
                log.warning("Не удалось подготовить запрос имени устройства: %s", exc)
        self._pending_password = None
        self._pending_password_key = None
        self._pending_token = None
        self._pending_token_url = None
        self._router_client = None
        self._router_client_key = None
        for item in self.switches:
            item.pop("new", None)
        self.refresh_switches_tab()
        self.mark_changed(value=False)
        return True
    
    def on_closing(self):
        """Обработчик закрытия окна"""      
        if any(self.has_unsaved_changes.values()):
            response = messagebox.askyesnocancel(
                "Несохраненные изменения",
                "У вас есть несохраненные изменения. Сохранить перед выходом?"
            )
            if response is None:  # Cancel
                return
            elif response:  # Yes
                if not self.on_save():
                    return

        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.REG_PATH) as key:
                is_zoomed = 1 if self.root.state() == "zoomed" else 0
                winreg.SetValueEx(key, "Maximized", 0, winreg.REG_DWORD, is_zoomed)
                if is_zoomed:
                    geom = self.root.wm_geometry()
                else:
                    geom = self.root.geometry()
                winreg.SetValueEx(key, "Geometry", 0, winreg.REG_SZ, geom)
        except Exception:
            pass
        self.root.destroy()
    def get_policy_and_interface_data(self, client):
        """Получает политики и интерфейсы, используя одну сессию роутера."""
        try:
            responses = [client.request("GET", path) for path in
                         ("/rci/ip/policy", "/rci/show/interface")]
            for response in responses:
                response.raise_for_status()
            return tuple(response.json() for response in responses)
        except (requests.exceptions.RequestException, ValueError) as exc:
            if isinstance(exc, AuthError):
                message = str(exc)
            elif isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
                message = "Роутер недоступен: проверьте адрес и подключение"
            else:
                message = f"Ошибка ответа роутера: {exc}"
            log.error("Настройки: %s", message)
            self.root.after(0, lambda message=message: self.sb.set_error(message))
            return None, None


    def update_data_from_router(self, refresh_name=True):

        if self.is_request_fetching:
            return
        self.is_request_fetching = True

        router_url = self.router_url_entry.get().strip()
        username = self.router_username.strip()
        password = self._password_for(router_url, username)
        try:
            token = self._token_for(router_url)
            key = (normalize_url(router_url), username, password, self.router_auth_method, token)
            if key != self._router_client_key:
                self._router_client = KeeneticClient(router_url, username, password, logger=log, registry_path=self.REG_PATH,
                                                     credential_type=self.router_auth_method, token=token)
                self._router_client_key = key
            client = self._router_client
            mac = self.device_mac_entry.get().strip()
            if refresh_name and mac:
                refresh_device_name(self.config_file, client, mac, self.on_device_name)
        except ValueError as exc:
            self.is_request_fetching = False
            self.root.after(0, lambda message=str(exc): self.sb.set_error(message))
            return
        def process_received_data(policy_json, interface_json):
            if policy_json is None or interface_json is None:
                return
            if client.used_ndw2_fallback:
                self.sb.set_success("Роутер доступен, данные обновлены (резервная авторизация NDW2).")
            else:
                self.sb.set_success("Роутер доступен, данные обновлены.")
            def get_policy_data(policyID, interface):
                """Получение данных политики из роутера"""          
                policy = policy_json[policyID]
                return {
                            "policy_enabled": policy["permit"][0]["enabled"],
                            "policy_description": policy.get("description", ""),
                            "interface_name": interface.get("interface-name", ""),
                            "interface_description": interface.get("description", ""),
                            "interface_link": interface.get("link", ""),
                        }
            initial_start = False
            if self.config.get("switches",[]): #При первой инциализации в основном конфиге нет данных о переключателях
                # Для существующих политик получаем актуальные данные, если политика отсутствует в роутере данные будут {}       
                for item in self.switches:
                    policyID = item["id"]
                    if policyID in policy_json:
                        policy = policy_json[policyID]
                        interface=interface_json.get(policy["permit"][0]["interface"], {})
                        item["policy_data"] = get_policy_data(policyID, interface)
                    else:
                        # Отсутствующие политики возврвщают пустой словарь и помечатся тегом недоступно
                        item["policy_data"] = {} 
            else:
                initial_start = True
                self.switches = [] # При первом запуске если получены данные из роутера обнуляем switches
                                   # Если данные из роутера не получены, то в switches останется список инициализации из load_config (ветвь с дефолтными данными)
            # Для отсутствующих политик создаем записи имя подставляем из policy description (имени заданном в роутере)
            existing_policies = [item["id"] for item in self.switches]
            absent_policies  = list(set(policy_json.keys())-set(existing_policies))
            for policyID in absent_policies:
                policy = policy_json[policyID]
                interface = interface_json.get(policy["permit"][0]["interface"], {})
                new_item = {
                    "id": policyID,
                    "name": policy.get("description", policyID),
                    "enabled": initial_start, # Если это первый запуск, то новые политики по умолчанию включены, иначе выключены, так как пользователь их не добавлял
                    "new": True, # Помечаем как новый, чтобы выделить жирным
                    "policy_data": get_policy_data(policyID, interface)
                }
                self.switches.append(new_item)

            if initial_start:
                # При первом запуске сортируем по id
                self.switches.sort(key=lambda x: int(x["id"].replace("Policy", "")))
            # Проверка есть ли в активных переключателях недоступные политики и спрашиваем пользователя, перенести их в панель скрытых
            for item in self.switches:
                if item.get("enabled", True) and not item.get("policy_data", {}):
                    responce = messagebox.askyesno(
                        "Внимание! Недоступная политика",
                        f"Переключатель {item['id']} ({item['name']}) недоступен в роутере \n Вероятно он был удален в его настройках \n\n Перенести его в панель скрытых?"
                    )
                    if responce:
                        item["enabled"]=False
                        self.mark_changed("switches")
            self.refresh_switches_tab()
            return
        def process_send_request():
            try:
                policy_json, interface_json = self.get_policy_and_interface_data(client)
                self.root.after(0, lambda: process_received_data(policy_json, interface_json))
            finally:
                self.is_request_fetching = False
        threading.Thread(target=process_send_request, daemon=True).start()



def autorun (enable=True):
    """Добавляет или удаляет программу из автозагрузки Windows"""
    try:       
        reg_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_ALL_ACCESS) as reg_key:
            if enable:
                winreg.SetValueEx(reg_key, APP_NAME, 0, winreg.REG_SZ, sys.executable)
                return True, ""
            else:
                try:
                    winreg.DeleteValue(reg_key, APP_NAME)
                    return True, ""
                except FileNotFoundError:
                    return True, ""
    except Exception as e:
        error_message = f"Не удалось {'добавить' if enable else 'удалить'} из автозагрузки: {e}"
        return False, error_message
def is_autorun_enabled():
    """Проверяет, добавлена ли программа в автозагрузку Windows (только наличие ключа)"""
    try:
        reg_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_READ) as key:
            try:
                # Пытаемся прочитать значение – если ошибки нет, ключ существует
                winreg.QueryValueEx(key, APP_NAME)
                return True
            except FileNotFoundError:
                return False
    except Exception as e:
        log.debug("Ошибка", f"Не удалось проверить автозагрузку: {e}")
        return False
class SB:
    """Класс-обертка над tk.Label для удобного управления статус-баром."""
    def __init__(self, label_widget: tk.Label):
        # Сохраняем ссылку на существующий виджет tk.Label внутри класса
        self.label = label_widget

        # Запоминаем оригинальные (дефолтные) настройки, которые были при создании
        self.original_config = {
            "text": self.label.cget("text"),
            "fg": self.label.cget("fg"),
            "bg": self.label.cget("bg"),
            "font": self.label.cget("font"),
        }

    def set_success(self, text="Сохранено успешно"):
        """Переключает статус-бар в режим успеха (зеленый цвет)."""
        self.label.config(
            text=f"✔ {text}",
            fg="#2E7D32",  # Приятный темно-зеленый
            font=("Arial", 10, "bold"),
        )

    def set_error(self, text="Ошибка при выполнении операции"):
        """Переключает статус-бар в режим ошибки (красный цвет)."""
        self.label.config(
            text=f"⚠ {text}",
            fg="#D32F2F",  # Заметный красный
            font=("Arial", 10, "bold"),
        )

    def set_loading(self, text="Пожалуйста, подождите..."):
        """Переключает статус-бар в режим ожидания/загрузки (серый цвет)."""
        self.label.config(
            text=f"⏳ {text}",
            fg="#757575",  # Серый цвет
            font=("Arial", 10, "italic"),
        )

    def set_custom(self, text, fg=None, bg=None, font=None):
        """Метод для передачи любых кастомных параметров на лету."""
        self.label.config(
            text=text,
            fg=fg or self.original_config["fg"],
            bg=bg or self.original_config["bg"],
            font=font or self.original_config["font"],
        )

    def reset(self):
        """Мгновенно сбрасывает статус-бар к первоначальному виду."""
        self.label.config(**self.original_config)
class ToolTip:
    def __init__(self, widget, text, posX=20, posY=-40):
        self.posX = posX
        self.posY = posY
        self.widget = widget
        self.text = text
        self.tip_window = None
        self.id = None
        self.widget.bind("<Enter>", self.enter)
        self.widget.bind("<Leave>", self.leave)

    def enter(self, event=None):
        self.schedule()

    def leave(self, event=None):
        self.unschedule()
        self.hide_tip()

    def schedule(self):
        self.unschedule()
        self.id = self.widget.after(500, self.show_tip) # Задержка 500 мс перед показом

    def unschedule(self):
        if self.id:
            self.widget.after_cancel(self.id)
            self.id = None

    def show_tip(self):
        if self.tip_window or not self.text:
            return
        # Позиционируем подсказку рядом с курсором
        x, y = self.widget.winfo_rootx() + self.posX, self.widget.winfo_rooty() + self.posY
        self.tip_window = tk.Toplevel(self.widget)
        self.tip_window.wm_overrideredirect(True)
        self.tip_window.wm_geometry(f"+{x}+{y}")
        label = tk.Label(self.tip_window, text=self.text, justify=tk.LEFT,
                         background="#ffffe0", relief=tk.SOLID, borderwidth=1)
        label.pack()

    def hide_tip(self):
        if self.tip_window:
            self.tip_window.destroy()
            self.tip_window = None

class AuthDialog(tk.Toplevel):
    """Изменения применяются кнопкой ОК и записываются при сохранении настроек."""

    def __init__(self, settings, url):
        super().__init__(settings.root)
        self.withdraw()
        self.settings = settings
        self.url = url
        self.results = queue.Queue(maxsize=1)
        self.checking = False
        self.title("Авторизация роутера")
        self.transient(settings.root)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.cancel)

        frame = ttk.Frame(self, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        self.method = tk.StringVar(value=settings.router_auth_method)
        methods = ttk.Frame(frame)
        methods.pack(anchor=tk.W, pady=(0, 8))
        self.password_radio = ttk.Radiobutton(methods, text="По паролю", value="password", variable=self.method, command=self._show_method)
        self.password_radio.pack(side=tk.LEFT, padx=(0, 12))
        self.token_radio = ttk.Radiobutton(methods, text="По токену", value="token", variable=self.method, command=self._show_method)
        self.token_radio.pack(side=tk.LEFT)

        self.password_frame = ttk.Frame(frame)
        ttk.Label(self.password_frame, text="Имя пользователя:").grid(row=0, column=0, sticky=tk.W, pady=4)
        self.username_entry = ttk.Entry(self.password_frame, width=30)
        add_entry_context_menu(self.username_entry)
        self.username_entry.insert(0, settings.router_username)
        self.username_entry.grid(row=0, column=1, sticky=tk.EW, pady=4)
        ttk.Label(self.password_frame, text="Новый пароль:").grid(row=1, column=0, sticky=tk.W, pady=4)
        self.password_entry = ttk.Entry(self.password_frame, width=30, show="•")
        add_entry_context_menu(self.password_entry)
        self.password_entry.grid(row=1, column=1, sticky=tk.EW, pady=4)
        ttk.Label(self.password_frame, text="Пустое поле: использовать ранее введённый или сохранённый пароль.",
                  wraplength=340).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(4, 8))

        self.token_frame = ttk.Frame(frame)
        ttk.Label(self.token_frame, text="Текущий токен:").grid(row=0, column=0, sticky=tk.W, pady=4)
        token_read_error = False
        try:
            current_token = settings._token_for(url) or load_token(url, registry_path=settings.REG_PATH)
            token_text = mask_token(current_token)
        except (OSError, UnicodeError, ValueError):
            token_text = 'Не удалось прочитать'
            token_read_error = True
        self.token_label = ttk.Label(self.token_frame, text=token_text)
        self.token_label.grid(row=0, column=1, sticky=tk.W, pady=4)
        ttk.Label(self.token_frame, text="Новый токен:").grid(row=1, column=0, sticky=tk.W, pady=4)
        self.token_entry = ttk.Entry(self.token_frame, width=30, show="•")
        add_entry_context_menu(self.token_entry)
        self.token_entry.grid(row=1, column=1, sticky=tk.EW, pady=4)
        ttk.Label(self.token_frame, text="Пустое поле: использовать ранее введённый или сохранённый токен.",
                  wraplength=340).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(4, 8))
        ttk.Label(frame, text="«ОК» применяет ввод; сохранение — кнопкой «Сохранить» в настройках.",
                  wraplength=340).pack(anchor=tk.W, pady=(0, 8))
        self.buttons = ttk.Frame(frame)
        self.buttons.pack(anchor=tk.E)
        self.auth_button = ttk.Button(self.buttons, text="Авторизовать", command=self.authorize)
        self.auth_button.pack(side=tk.LEFT, padx=(0, 8))
        self.ok_button = ttk.Button(self.buttons, text="ОК", command=self.accept)
        self.ok_button.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(self.buttons, text="Отменить", command=self.cancel).pack(side=tk.LEFT)
        self._show_method()
        if token_read_error:
            settings.sb.set_error('Не удалось прочитать сохранённый токен')

        # Сначала рассчитываем размер, затем показываем окно по центру настроек.
        settings.root.update_idletasks()
        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        x = settings.root.winfo_rootx() + (settings.root.winfo_width() - width) // 2
        y = settings.root.winfo_rooty() + (settings.root.winfo_height() - height) // 2
        if x < 0:
            x += width - self.winfo_screenwidth()
        if y < 0:
            y += height - self.winfo_screenheight()
        self.geometry(f"{x:+d}{y:+d}")
        self.deiconify()
        self.grab_set()
        (self.token_entry if self.method.get() == 'token' else self.username_entry).focus_set()

    def _show_method(self):
        self.password_frame.pack_forget()
        self.token_frame.pack_forget()
        selected = self.token_frame if self.method.get() == 'token' else self.password_frame
        selected.pack(fill=tk.X, before=self.buttons)
        token_over_http = self.method.get() == 'token' and urlsplit(normalize_url(self.url)).scheme != 'https'
        self.auth_button.config(state=tk.DISABLED if token_over_http else tk.NORMAL)
        if token_over_http:
            self.settings.sb.set_custom('Для авторизации по токену нужен адрес HTTPS.')
        elif self.method.get() == 'password':
            self.settings.sb.set_custom('Выбрана авторизация по паролю.')
        else:
            self.settings.sb.set_custom('Выбрана авторизация по токену.')

    def cancel(self):
        if self.checking:
            self.settings.sb.set_custom("Проверка продолжается в фоне; результат отменён.")
        else:
            self.settings.sb.set_custom("Изменения авторизации отменены.")
        self.destroy()

    def accept(self):
        method = self.method.get()
        if method == 'password':
            username = self.username_entry.get().strip()
            password = self.password_entry.get()
            if password and not username:
                self.settings.sb.set_error("Укажите имя пользователя для нового пароля")
                return
            if password:
                self.settings._pending_password = password
                self.settings._pending_password_key = (normalize_url(self.url), username)
            elif self.settings._password_for(self.url, username) is None:
                self.settings._pending_password = None
                self.settings._pending_password_key = None
            self.settings.router_username = username
            self.settings.mark_changed("router_username", value=username != self.settings.config.get("router_username", ""))
            self.settings.mark_changed("router_password", value=bool(self.settings._pending_password))
        else:
            token = self.token_entry.get()
            if token:
                try:
                    validate_token(token)
                except ValueError as exc:
                    self.settings.sb.set_error(str(exc))
                    return
                self.settings._pending_token = token
                self.settings._pending_token_url = normalize_url(self.url)
            elif self.settings._token_for(self.url) is None:
                self.settings._pending_token = None
                self.settings._pending_token_url = None
            self.settings.mark_changed("router_token", value=bool(self.settings._pending_token))
        self.settings.router_auth_method = method
        self.settings.mark_changed("router_auth_method", value=method != self.settings.config.get("router_auth_method", "password"))
        self.settings._router_client = None
        self.settings._router_client_key = None
        self.settings.sb.set_custom('Настройки авторизации применены. Для записи нажмите «Сохранить».')
        self.destroy()

    def _set_checking(self, checking):
        self.checking = checking
        state = tk.DISABLED if checking else tk.NORMAL
        for widget in (self.auth_button, self.ok_button, self.username_entry, self.password_entry,
                       self.token_entry, self.password_radio, self.token_radio):
            widget.config(state=state)
        if not checking:
            self._show_method()

    def authorize(self):
        method = self.method.get()
        username = self.username_entry.get().strip()
        password = None
        token = None
        if method == 'password':
            if not username:
                self.settings.sb.set_error("Укажите имя пользователя роутера")
                self.username_entry.focus_set()
                return
            password = self.password_entry.get() or self.settings._password_for(self.url, username)
        else:
            if urlsplit(normalize_url(self.url)).scheme != 'https':
                self.settings.sb.set_custom('Для авторизации по токену нужен адрес HTTPS.')
                return
            token = self.token_entry.get() or self.settings._token_for(self.url)
            if token:
                try:
                    validate_token(token)
                except ValueError as exc:
                    self.settings.sb.set_error(str(exc))
                    return
        self._set_checking(True)
        self.settings.sb.set_loading("Проверка авторизации...")
        threading.Thread(target=self._check_login, args=(method, username, password, token), daemon=True).start()
        self.after(100, self._show_result)

    def _check_login(self, method, username, password, token):
        # Фоновый поток не обращается к виджетам Tkinter.
        client = None
        try:
            client = KeeneticClient(self.url, username, password, logger=log,
                                    registry_path=self.settings.REG_PATH, credential_type=method, token=token)
            result = client.authenticate()
            self.results.put((True, result, client.used_ndw2_fallback))
        except AuthError as exc:
            self.results.put((False, str(exc), False))
        except requests.exceptions.SSLError:
            self.results.put((False, "Ошибка проверки HTTPS-сертификата роутера", False))
        except requests.exceptions.RequestException:
            self.results.put((False, "Ошибка подключения к роутеру", False))
        except Exception as exc:
            self.results.put((False, f"Ошибка проверки авторизации: {type(exc).__name__}", False))
        finally:
            if client is not None:
                client.session.close()

    def _show_result(self):
        try:
            success, result, fallback = self.results.get_nowait()
        except queue.Empty:
            self.after(100, self._show_result)
            return
        self._set_checking(False)
        if success and result == 'existing':
            self.settings.sb.set_custom("Роутер доступен без входа: пароль не проверен.")
        elif success:
            suffix = " (резервный переход)" if fallback else ""
            method = "по токену" if result == 'токен' else result
            self.settings.sb.set_success(f"Авторизация {method} выполнена{suffix}.")
        else:
            log.error("Настройки: %s", result)
            self.settings.sb.set_error(result)

class MessageBox_Chkbox(tk.Toplevel):

    def __init__(self, parent, title, message, checkbox_text):
        super().__init__(parent)

        # Размеры окна сообщения
        WIDTH = 350
        HEIGHT = 180

        x = parent.winfo_x() + (parent.winfo_width() // 2) - (WIDTH // 2)
        y = parent.winfo_y() + (parent.winfo_height() // 2) - (HEIGHT // 2)

        # Применяем всё ОДИН раз в самом начале конструктора
        self.geometry(f"{WIDTH}x{HEIGHT}+{x}+{y}")
        self.resizable(False, False)
        self.title(title)

        # Делаем окно модальным (блокирует родительское окно)
        self.transient(parent)
        self.grab_set()

        # Результаты работы окна
        self.result_ok = False
        self.checkbox_value = tk.BooleanVar(value=False)

        # Контейнер для отступов
        frame = ttk.Frame(self, padding=15)
        frame.pack(fill="both", expand=True)

        # Текст сообщения
        lbl_msg = ttk.Label(frame, text=message, wraplength=300, justify="left")
        lbl_msg.pack(anchor="w", pady=(0, 15))

        # Чекбокс
        cb = ttk.Checkbutton(
            frame, text=checkbox_text, variable=self.checkbox_value
        )
        cb.pack(anchor="w", pady=(0, 15))

        # Блок кнопок
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(anchor="e")

        btn_ok = ttk.Button(btn_frame, text="OK", command=self.on_ok)
        btn_ok.pack(side="left", padx=(0, 5))

        btn_cancel = ttk.Button(
            btn_frame, text="Cancel", command=self.on_cancel
        )
        btn_cancel.pack(side="left")

        # Ждем закрытия окна
        self.wait_window(self)

    def on_ok(self):
        self.result_ok = True
        self.destroy()

    def on_cancel(self):
        self.result_ok = False
        self.destroy()

def main():
    root = tk.Tk()
    gui = SettingsGUI(root)
    root.mainloop()

if __name__ == "__main__":
    print("!!! ВНИМАНИЕ: settings_gui.py запущен как основной скрипт !!!")
    main()
