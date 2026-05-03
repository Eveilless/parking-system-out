import time
import threading
import json
import serial
import os
import ui
import psutil
import shutil
import datetime
import logging
import platform
import subprocess
import requests
import pygame
from logging.handlers import RotatingFileHandler
from pymodbus.client import ModbusTcpClient
from pymodbus import FramerType
from escpos.printer import Usb
from dotenv import load_dotenv

from transaction import validate_ticket, validate_emoney, validate_rfid, update_translog, attempt_deduction
from handlers import sound_handler, serial_handler, oled_handler

# --- Constants ---
# Modbus
SLAVE_ID_INPUT = 1
COIL_ADDRESS_INPUT = 0x0081
INPUT_COUNT = 8
REG_BUTTON_TICKET = 2
REG_LOOP_SENSOR = 0
SLAVE_ID_OUTPUT = 2
COIL_ADDRESS_OUTPUT = 0
COIL_BARRIER_GATE = 0


class ParkingOutController:
    def __init__(self):
        # --- System State Machine ---
        # States: "IDLE", "WAITING_INPUT", "PROCESSING", "WAITING_EXIT"
        self.system_state = "IDLE" 
        self.active_transaction_data = {}
        self.ip_address = '127.0.0.1'

        # --- Concurrency ---
        self.lock = threading.RLock()
        self.modbus_read_interval = 0.1
        self.prev_button_value = None
        self.running = True
        self.last_print_time = 0

        # --- Hardware Clients & Config ---
        self.client_modbus = None
        self.serial_emoney = None
        self.serial_rfid = None
        self.serial_qr = None

        self.MODBUS_HOST = os.getenv('ETH_HOST')
        self.MODBUS_PORT = int(os.getenv('ETH_PORT', '502'))
        self.MODBUS_TIMEOUT = 3

        self.PRINTER_VENDOR = None
        self.PRINTER_PRODUCT = None
        self.PRINTER_IN_EP = None
        self.PRINTER_OUT_EP = None

        # --- UI & UX ---
        self.main_widget = None
        self.welcome_text = os.getenv("WELCOME_TEXT", "SELAMAT DATANG DI TAZAKA PARKING SYSTEM")
        self.active_transaction_file = os.getenv('ACTIVE_TRANSACTION_FILE', 'active_transaction.json')

    def _setup_logging(self):
        log_file = "parking_out_system.log"
        handler = RotatingFileHandler(log_file, maxBytes=10*1024*1024, backupCount=5)
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - [%(threadName)s] - %(message)s')
        handler.setFormatter(formatter)
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)
        logging.info("================== System Starting ==================")
        print("✅ Logging configured.")

    def _get_local_ip(self):
        try:
            proc = subprocess.Popen(["hostname", "-I"], stdout=subprocess.PIPE, universal_newlines=True)
            out, _ = proc.communicate()
            self.ip_address = out.split(' ')[0].strip()
            print(f"✅ System IP: {self.ip_address}")
        except Exception as e:
            self.ip_address = "Unknown"
            print(f"❌ Failed to get IP: {e}")

    def _print_to_oled(self, row_one='', row_two='', row_three=''):
        logging.info(f"OLED Display: R1='{row_one}', R2='{row_two}'")
        oled_handler.print_oled(self.ip_address, row_one, row_two, row_three)

    # ===============================================================
    # FUNGSI UI BANTUAN (Diadaptasi dari Sistem Lama)
    # ===============================================================
    
    def _update_ui_welcome(self, text):
        self.main_widget.mode = "welcome"
        self.main_widget.set_welcome_text(text.upper())
        self.main_widget.update()
        logging.info(f"UI Update: {text}")

    def _reset_ui_on_error(self, error_message, reset_to_scan=True):
        """Menampilkan error sejenak lalu kembali ke menu."""
        logging.error(f"Transaction Error: {error_message}")
        self._print_to_oled("Error", str(error_message))
        self.main_widget.mode = "payment"
        self.main_widget.set_welcome_text(f"ERROR: {str(error_message)}".upper())
        self.main_widget.update()
        
        time.sleep(3) # Tahan UI error selama 3 detik
        
        with self.lock:
            # Jika mobil belum pergi selama 3 detik itu, kembalikan ke mode input
            if reset_to_scan and self.system_state == "PROCESSING":
                self.system_state = "WAITING_INPUT"
                self._update_ui_welcome("SILAHKAN TEMPELKAN KARTU ATAU SCAN TIKET")

    def _open_gate_and_show_success(self, success_message):
        """Buka gate, tampilkan sukses, ubah state ke WAITING_EXIT."""
        with self.lock:
            self._write_coil(COIL_BARRIER_GATE, True)
            self._update_ui_welcome(success_message)
            self._print_to_oled("Success", "Gate Opened")
            sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
            self.system_state = "WAITING_EXIT"
            logging.info("Gate opened and success message shown. State -> WAITING_EXIT")

    def _reset_system_state(self, message="System Ready"):
        """Kembalikan ke status awal (IDLE)."""
        with self.lock:
            self.system_state = "IDLE"
            self.active_transaction_data = {}
            self._write_coil(COIL_BARRIER_GATE, False)

        if os.path.exists(self.active_transaction_file):
            os.remove(self.active_transaction_file)
        
        if os.path.exists("lpr.txt"):
            os.remove("lpr.txt")

        ui.switch_to_welcome_mode()
        self._update_ui_welcome(self.welcome_text)
        self._print_to_oled(message)
        logging.info(f"System reset to IDLE. Reason: {message}")

    # ===============================================================
    # KONEKSI & HARDWARE MODBUS
    # ===============================================================

    def _connect_modbus(self):
        self.client_modbus = ModbusTcpClient(
            host=self.MODBUS_HOST, port=self.MODBUS_PORT, framer=FramerType.RTU,
            timeout=self.MODBUS_TIMEOUT, retries=1
        )
        if self.client_modbus.connect():
            print(f"✅ Modbus client connected.")
            return True
        print(f"❌ Failed to connect to Modbus server.")
        return False

    def _write_coil(self, address, state):
        try:
            result = self.client_modbus.write_coil(
                address=COIL_ADDRESS_OUTPUT + address, value=bool(state), slave=SLAVE_ID_OUTPUT
            )
            return not result.isError()
        except Exception as e:
            logging.error(f"Modbus write exception: {e}")
            return False

    # ===============================================================
    # MAIN LOOP SENSOR MODBUS (State Machine Driver)
    # ===============================================================

    def _process_inputs_loop(self):
        """Membaca Modbus dan mengatur transisi State Machine."""
        while self.running:
            try:
                response = self.client_modbus.read_holding_registers(
                    address=COIL_ADDRESS_INPUT, count=INPUT_COUNT, slave=SLAVE_ID_INPUT
                )

                if not response or response.isError():
                    time.sleep(self.modbus_read_interval)
                    continue

                current_values = response.registers
                loop_val = current_values[REG_LOOP_SENSOR]
                btn_val = current_values[REG_BUTTON_TICKET]

                with self.lock:
                    # 1. State: IDLE -> WAITING_INPUT (Mobil Datang)
                    if self.system_state == "IDLE":
                        if loop_val == 1:
                            self.system_state = "WAITING_INPUT"
                            logging.info("Kendaraan terdeteksi. State: IDLE -> WAITING_INPUT")
                            self._update_ui_welcome("SILAHKAN TEMPELKAN KARTU ATAU SCAN TIKET")
                            self._print_to_oled("Vehicle Detected")
                            sound_handler.play_vehicle_detected_sound("../assets/print_ticket.mp3")
                            
                            # Bersihkan buffer saat mobil baru tiba
                            for ser in [self.serial_emoney, self.serial_rfid, self.serial_qr]:
                                if ser and ser.is_open:
                                    ser.reset_input_buffer()

                    # 2. State: WAITING_INPUT atau PROCESSING (Menunggu aksi user)
                    elif self.system_state in ["WAITING_INPUT", "PROCESSING"]:
                        if loop_val == 0:
                            logging.info(f"Kendaraan pergi saat {self.system_state}. Batal. -> IDLE")
                            serial_handler.send_cancel_command(self.serial_emoney)
                            self._reset_system_state("Kendaraan Pergi")

                    # 3. State: WAITING_EXIT (Gerbang terbuka, tunggu mobil lewat)
                    elif self.system_state == "WAITING_EXIT":
                        if loop_val == 0:
                            logging.info("Kendaraan telah keluar. Tutup gate. State -> IDLE")
                            serial_handler.send_cancel_command(self.serial_emoney)
                            self._reset_system_state("System Ready")
                        
                        # Logic tombol cetak struk
                        elif btn_val == 1:
                            current_time = time.time()
                            
                            # Jeda minimal 3 detik antar cetakan (mencegah double print)
                            if current_time - self.last_print_time > 3.0:
                                logging.info("Tombol ditekan di WAITING_EXIT. Mencetak struk...")
                                self.last_print_time = current_time
                                threading.Thread(target=self._handle_invoice_printing, daemon=True).start()
                            else:
                                logging.info("Tombol ditekan, tapi diabaikan (Cooldown anti-spam).")

                self.prev_button_value = btn_val

            except Exception as e:
                logging.error(f"Input loop error: {e}")

            time.sleep(self.modbus_read_interval)

    # ===============================================================
    # LOGIKA TRANSAKSI (E-MONEY, QR, RFID)
    # ===============================================================

    def _save_active_transaction(self, data):
        with self.lock:
            self.active_transaction_data = data
        with open(self.active_transaction_file, "w") as f:
            json.dump(data, f, indent=4)
        
        nameCSV = str(data.get('ticket_code')) + ".tyto"
        with open(nameCSV, 'w') as f:
            f.write(data.get('ticket_code', '') + "\n")

    def _emoney_loop(self):
        emoney_port = os.getenv('SERIAL_PORT')
        emoney_baudrate = int(os.getenv('BAUDRATE', 38400))

        while self.running:
            try:
                if not self.serial_emoney or not self.serial_emoney.is_open:
                    try:
                        self.serial_emoney = serial.Serial(emoney_port, emoney_baudrate, timeout=1)
                    except serial.SerialException:
                        time.sleep(3)
                        continue

                # Kunci sistem hanya berlaku saat di state WAITING_INPUT
                with self.lock:
                    if self.system_state != "WAITING_INPUT":
                        time.sleep(0.1)
                        continue

                success_read, card_data, self.serial_emoney = serial_handler.check_balance(self.serial_emoney)
                if not success_read:
                    time.sleep(0.1)
                    continue

                # Amankan Lock: Kita ubah ke PROCESSING
                with self.lock:
                    if self.system_state != "WAITING_INPUT":
                        continue # Keburu diambil QR/RFID
                    self.system_state = "PROCESSING"
                
                # --- MULAI PROSES E-MONEY ---
                try:
                    card_number = card_data.get('card_number')
                    if not card_number:
                        raise ValueError("Tidak dapat nomor kartu dari reader")

                    self._update_ui_welcome(f"VALIDATE: {card_number}")
                    success_val, response = validate_emoney(card_number)

                    if not success_val:
                        raise ValueError(response.get("message", "Validasi E-Money Gagal"))

                    self._save_active_transaction(response)

                    if response.get("status_gate") == "payed":
                        update_translog(response, None, None, None)
                        self._open_gate_and_show_success(f"LUNAS: {card_number}")
                        
                    elif response.get("status_gate") == "generated":
                        total_price = int(response.get('total_price') or 0)
                        
                        if total_price == 0:
                            update_translog(response, None, None, None)
                            self._open_gate_and_show_success(f"GRATIS: {card_number}")
                        else:
                            payment_data = {
                                "Ticket Code": response.get('ticket_code'), 
                                "Waktu Masuk": response.get('start_time'),
                                "Total Harga": total_price,
                                "Plat Nomor": response.get('plat')
                            }
                            
                            self.main_widget.mode = "payment"
                            self.main_widget.set_payment_data(payment_data)
                            self.main_widget.set_vehicle_image(response.get("foto"))
                            self.main_widget.update()

                            virtualCode = response.get("virtual_code")
                            if virtualCode:
                                self._handle_qris_printing(virtualCode)

                            time.sleep(1)
                            self.main_widget.mode = "payment"
                            self.main_widget.set_welcome_text("PROSES PEMBAYARAN... JANGAN LEPASKAN KARTU")
                            self.main_widget.update()
                            time.sleep(0.5)
                            
                            self._handle_payment_loop()
                    else:
                        raise ValueError("Status gate tidak dikenal.")

                except ValueError as ve:
                    if "Tidak dapat nomor kartu" not in str(ve):
                        self._reset_ui_on_error(str(ve))
                except Exception as e:
                    self._reset_ui_on_error(str(e))
                
                if self.serial_emoney and self.serial_emoney.is_open:
                    self.serial_emoney.reset_input_buffer()

            except Exception as e:
                time.sleep(0.1)

    def _handle_payment_loop(self):
        MAX_ATTEMPTS = 2
        payment_attempts = 0

        # --- PERBAIKAN: Penanganan Transisi Hardware E-Money ---
        logging.info("Menyiapkan reader E-Money untuk pemotongan...")
        
        # 1. Bersihkan buffer sisa "Cek Saldo" dari emoney_loop sebelumnya
        if self.serial_emoney and self.serial_emoney.is_open:
            self.serial_emoney.reset_input_buffer()
            self.serial_emoney.reset_output_buffer()
        
        # 2. Beri jeda/nafas untuk reader mereset state internalnya
        # (Waktu ini cukup agar orang yang baru saja men-scan QR, 
        # punya waktu untuk memindahkan tangannya mengambil kartu E-Money)
        time.sleep(1.0) 
        # --------------------------------------------------------

        while payment_attempts < MAX_ATTEMPTS:
            # Pastikan mobil belum kabur
            with self.lock:
                if self.system_state == "IDLE":
                    return False

            logging.info(f"Mencoba potong saldo (Percobaan {payment_attempts + 1}/{MAX_ATTEMPTS})")
            
            # --- PERBAIKAN: Pastikan buffer bersih sebelum setiap attempt ---
            if self.serial_emoney and self.serial_emoney.is_open:
                self.serial_emoney.reset_input_buffer()
            # ---------------------------------------------------------------
            
            response = attempt_deduction(self.serial_emoney)

            if response and response.get('success'):
                card_data = response.get("data", {})
                
                with self.lock:
                    self.active_transaction_data.update(card_data)
                self._save_active_transaction(self.active_transaction_data)

                # Ambil translog dan plate dengan aman
                translog_str = response.get("translog", "")
                plate_str = response.get("plate", "")

                try:
                    update_translog(self.active_transaction_data,
                                    translog_str, card_data, plate_str)
                except Exception as e:
                    logging.error(f"Translog error: {e}")

                card_type = card_data.get("card_type", "E-Money")
                card_number = card_data.get("card_number", "")
                balance = card_data.get("balance", 0)
                text_info_payment = f"{card_type} | {card_number} | Rp. {balance:,.0f}".replace(
                    ",", ".")

                self._open_gate_and_show_success(text_info_payment)
                return True

            elif response and response.get("message") != "No card detected":
                payment_attempts += 1
                remaining_attempts = MAX_ATTEMPTS - payment_attempts
                error_message = response.get('message', 'GAGAL').upper()

                if remaining_attempts > 0:
                    display_text = f"{error_message}\nSISA {remaining_attempts} PERCOBAAN"
                    self._reset_ui_on_error(display_text, reset_to_scan=False)

                    self.main_widget.mode = "payment"
                    self.main_widget.set_welcome_text(
                        "PROSES... JANGAN LEPASKAN KARTU")
                    self.main_widget.update()
                    time.sleep(1) # Beri waktu orang meletakkan ulang kartu
                else:
                    self._reset_ui_on_error(
                        "TRANSAKSI DIBATALKAN\nBATAS PERCOBAAN HABIS", reset_to_scan=True)
            
            time.sleep(0.5)

        serial_handler.send_cancel_command(self.serial_emoney)
        sound_handler.play_vehicle_detected_sound("../assets/cancel.mp3")
        return False

    def _qr_code_loop(self):
        qr_port = os.getenv('SERIAL_PORT_QR')
        while self.running:
            try:
                if not self.serial_qr or not self.serial_qr.is_open:
                    try:
                        self.serial_qr = serial.Serial(qr_port, 9600, timeout=1)
                    except serial.SerialException:
                        time.sleep(3)
                        continue

                with self.lock:
                    if self.system_state != "WAITING_INPUT" or self.serial_qr.in_waiting == 0:
                        time.sleep(0.1)
                        continue
                    self.system_state = "PROCESSING"

                try:
                    data_qr = self.serial_qr.readline().decode('utf-8').strip()
                    if not data_qr:
                        raise ValueError("Data QR kosong")

                    self._update_ui_welcome(f"VALIDATE: {data_qr}")
                    success_val, response = validate_ticket(data_qr)
                    
                    if not success_val:
                        raise ValueError(response.get("message", "Validasi Tiket Gagal"))

                    self._save_active_transaction(response)

                    if response.get("status_gate") == "payed":
                        update_translog(response, None, None, None)
                        self._open_gate_and_show_success("Selamat Jalan")
                        
                    elif response.get("status_gate") == "generated":
                        total_price = int(response.get('total_price') or 0)
                        
                        if total_price == 0:
                            update_translog(response, None, None, None)
                            self._open_gate_and_show_success("Pembayaran Tidak Diperlukan")
                        else:
                            payment_data = {
                                "Ticket Code": response.get('ticket_code'), 
                                "Waktu Masuk": response.get('start_time'),
                                "Total Harga": total_price,
                                "Plat Nomor": response.get('plat')
                            }
                            self.main_widget.mode = "payment"
                            self.main_widget.set_payment_data(payment_data)
                            self.main_widget.set_vehicle_image(response.get("foto"))
                            self.main_widget.update()

                            virtualCode = response.get("virtual_code")
                            if virtualCode:
                                self._handle_qris_printing(virtualCode)

                            time.sleep(1)
                            self.main_widget.mode = "payment"
                            self.main_widget.set_welcome_text("PROSES PEMBAYARAN... JANGAN LEPASKAN KARTU")
                            self.main_widget.update()
                            self._handle_payment_loop()
                    else:
                        raise ValueError("Status gate tidak dikenal")

                except Exception as e:
                    self._reset_ui_on_error(str(e))
                
                if self.serial_qr:
                    self.serial_qr.reset_input_buffer()
            except Exception:
                time.sleep(0.1)

    def _rfid_loop(self):
        rfid_port = os.getenv('SERIAL_PORT_RFID')
        while self.running:
            try:
                if not self.serial_rfid or not self.serial_rfid.is_open:
                    try:
                        self.serial_rfid = serial.Serial(rfid_port, 9600, timeout=1)
                    except serial.SerialException:
                        time.sleep(3)
                        continue

                with self.lock:
                    if self.system_state != "WAITING_INPUT" or self.serial_rfid.in_waiting == 0:
                        time.sleep(0.1)
                        continue
                    self.system_state = "PROCESSING"

                try:
                    raw_data = self.serial_rfid.readline()
                    data_rfid, success_parse = self._parsing_rfid(raw_data)
                    
                    if not success_parse:
                        raise ValueError("Gagal parse RFID")

                    self._update_ui_welcome(f"VALIDATE RFID: {data_rfid}")
                    success_val, response = validate_rfid(data_rfid)

                    if success_val:
                        self._open_gate_and_show_success(f"TERIMA KASIH: {data_rfid} / {response.get('name', '-')}")
                    else:
                        raise ValueError(response.get("message", "Member Invalid"))

                except Exception as e:
                    self._reset_ui_on_error(str(e))
                
                if self.serial_rfid:
                    self.serial_rfid.reset_input_buffer()
            except Exception:
                time.sleep(0.1)

    def _qris_check_loop(self):
        server = os.getenv('SERVER')
        gate_id = os.getenv('IDLOOP1')
        if not server or not gate_id:
            return

        url_open = f"{server}/gate/open_qris?gate_id={gate_id}"
        url_close = f"{server}/gate/close_qris?gate_id={gate_id}"

        while self.running:
            try:
                with self.lock:
                    if self.system_state not in ["WAITING_INPUT", "PROCESSING"]:
                        time.sleep(0.5)
                        continue

                response = requests.get(url_open, timeout=3)
                if response.status_code == 200:
                    data = response.json()
                    if data.get("status") == "success" and data.get("action") == "open":
                        self._open_gate_and_show_success("Pembayaran QRIS Berhasil")
                        requests.get(url_close, timeout=3)
            except Exception:
                pass
            time.sleep(1.5)

    # ===============================================================
    # BANTUAN PARSER & PRINTER (Tetap Sama)
    # ===============================================================
    def _parsing_rfid(self, data):
        try:
            data_str = data.decode("utf-8", errors="ignore").strip()
            if data_str.startswith('\x02'): data_str = data_str[1:]
            if data_str.endswith('\x03'): data_str = data_str[:-1]
            data_str = data_str.strip()

            if len(data_str) <= 1: return "", False
            return str(int(data_str, 16)).zfill(10), True
        except:
            return "", False

    def _get_printer(self):
        try:
            p = Usb(self.PRINTER_VENDOR, self.PRINTER_PRODUCT, in_ep=self.PRINTER_IN_EP, out_ep=self.PRINTER_OUT_EP, timeout=5000, profile="TM-T88III")
            p.open()
            return p
        except:
            try:
                p = Usb(0x0483, 0x5743, timeout=5000, profile="TM-T88III")
                p.open()
                return p
            except:
                return None

    def _handle_invoice_printing(self):
        logging.info("Mencetak ulang invoice...")
        printer = None
        try:
            if not os.path.exists(self.active_transaction_file):
                return

            with open(self.active_transaction_file, "r") as file:
                data = json.load(file)

            printer = self._get_printer()
            if not printer: return

            printer.set(align='center', font='b', width=2, height=2)
            printer.text("STRUK PARKIR\n")
            printer.textln(os.getenv("LABEL_UP", ""))
            printer.set(align='left', font='a', width=1, height=1)
            printer.text("-" * 32 + "\n")

            price = int(float(data.get('total_price', 0) or 0))
            printer.text(f"ID      : {data.get('ticket_code', '-')}\n")
            printer.text(f"Gate    : {data.get('device_name', '-')}\n")
            printer.text(f"Masuk   : {data.get('start_time', '-')}\n")
            printer.text(f"Keluar  : {data.get('end_time', '-')}\n")
            printer.text(f"Harga   : Rp {price:,.0f}\n".replace(",", "."))

            if data.get('card_number'):
                printer.text(f"Kartu   : {data.get('card_number')}\n")
                printer.text(f"Saldo   : {data.get('balance', '-')}\n")

            printer.text("-" * 32 + "\n")
            printer.set(align='center', font='a', width=1, height=1)
            printer.textln(os.getenv("LABEL_DOWN", ""))
            printer.cut()
        except Exception as e:
            logging.error(f"Invoice print error: {e}")
        finally:
            if printer: printer.close()

    def _handle_qris_printing(self, virtual_code):
        printer = None
        try:
            printer = self._get_printer()
            if not printer: return

            printer.set(align='center', font='b', width=2, height=2)
            printer.text("QRIS PEMBAYARAN\n")
            printer.textln(os.getenv("LABEL_UP", ""))
            printer.set(align='center', font='a', width=1, height=1)
            printer.text("-" * 32 + "\n")
            printer.qr(str(virtual_code), size=8)
            printer.text("-" * 32 + "\n")
            printer.text("Silahkan bayar via QRIS.\nScan ulang tiket setelah lunas.\n\n")
            printer.cut()
        except Exception as e:
            pass
        finally:
            if printer: printer.close()

    def start(self):
        self._setup_logging()
        self._get_local_ip()

        if os.path.exists(self.active_transaction_file):
            os.remove(self.active_transaction_file)

        if setup_from_flash_drive():
            self.MODBUS_HOST = os.getenv('ETH_HOST')
            self.MODBUS_PORT = int(os.getenv('ETH_PORT', '502'))

        try:
            self.PRINTER_VENDOR = int(os.getenv('PRINTER_VENDOR'), 16) if os.getenv('PRINTER_VENDOR') else None
            self.PRINTER_PRODUCT = int(os.getenv('PRINTER_PRODUCT'), 16) if os.getenv('PRINTER_PRODUCT') else None
            self.PRINTER_IN_EP = int(os.getenv('PRINTER_IN_EP'), 16) if os.getenv('PRINTER_IN_EP') else None
            self.PRINTER_OUT_EP = int(os.getenv('PRINTER_OUT_EP'), 16) if os.getenv('PRINTER_OUT_EP') else None
        except:
            pass

        sound_handler.setup_sound()
        oled_handler.setup_oled()
        self.main_widget = ui.show_ui()
        
        serial_handler.initialize_device()
        
        # Kirim sinyal cancel ke reader E-Money saat awal menyala
        try:
            temp_serial = serial.Serial(os.getenv('SERIAL_PORT'), int(os.getenv("BAUDRATE", 38400)), timeout=1)
            serial_handler.send_cancel_command(temp_serial)
            temp_serial.close()
        except: pass

        if self._connect_modbus():
            threads = {
                self._emoney_loop: "EMoneyThread",
                self._rfid_loop: "RFIDThread",
                self._qr_code_loop: "QRCodeThread",
                self._qris_check_loop: "QRISCheckThread",
                self._process_inputs_loop: "ModbusInputThread"
            }
            for target, name in threads.items():
                threading.Thread(target=target, daemon=True, name=name).start()

        self._reset_system_state("System Ready")
        print("🚀 Parking Exit Controller (State Machine) Running...")
        ui.app.exec_()
        self.stop()

    def stop(self):
        self.running = False
        print("\n🔌 Shutting down...")
        if self.client_modbus: self.client_modbus.close()
        for ser in [self.serial_emoney, self.serial_rfid, self.serial_qr]:
            if ser and ser.is_open: ser.close()

# ===============================================================
# BANTUAN SETUP FLASH DISK (Tetap Sama)
# ===============================================================
def _get_removable_drives():
    found_drives = []
    try:
        partitions = psutil.disk_partitions()
        found_drives.extend([p.mountpoint for p in partitions if 'removable' in p.opts.lower()])
    except: pass
    if platform.system() == "Linux" and os.path.exists("/media/pi"):
        try:
            found_drives.extend([os.path.join("/media/pi", d) for d in os.listdir("/media/pi") if os.path.isdir(os.path.join("/media/pi", d))])
        except: pass
    return sorted(list(set(found_drives)))

def setup_from_flash_drive(project_directory=".", assets_folder="assets"):
    found_drives = _get_removable_drives()
    if not found_drives: return False

    drive_path = next((drive for drive in found_drives if os.path.exists(os.path.join(drive, ".env"))), None)
    if not drive_path: return False

    try:
        shutil.copy2(os.path.join(drive_path, ".env"), os.path.join(project_directory, ".env"))
        load_dotenv(dotenv_path=os.path.join(project_directory, ".env"), override=True)
        bg_file = os.getenv('BACKGROUND_IMAGE')
        if bg_file and os.path.exists(os.path.join(drive_path, bg_file)):
            os.makedirs(os.path.join(project_directory, assets_folder), exist_ok=True)
            shutil.copy2(os.path.join(drive_path, bg_file), os.path.join(project_directory, assets_folder, bg_file))
        return True
    except: return False

if __name__ == "__main__":
    controller = None
    try:
        controller = ParkingOutController()
        controller.start()
    except KeyboardInterrupt:
        pass
    finally:
        if controller: controller.stop()