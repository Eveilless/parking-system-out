import time
import threading
import json
import serial
import os
import ui
import psutil
import shutil
import logging
import pygame
import subprocess
import socket
import platform
import requests
from logging.handlers import RotatingFileHandler
from pymodbus.client import ModbusTcpClient
from pymodbus import FramerType
from pymodbus.exceptions import ModbusIOException
from escpos.printer import Usb
from dotenv import load_dotenv
from transaction import validate_ticket, validate_emoney, validate_rfid, update_translog, attempt_deduction
from handlers import sound_handler, serial_handler, oled_handler

# Modbus server configuration
HOST = None
PORT = None
TIMEOUT = 3

# Modbus parameters for input registers
SLAVE_ID_INPUT = 1
COIL_ADDRESS_INPUT = 0x0081
INPUT_COUNT = 8

# --- Konstanta Register ---
REG_BUTTON_TICKET = 2
REG_LOOP_SENSOR = 0

# Modbus parameters for output coils
SLAVE_ID_OUTPUT = 2
COIL_ADDRESS_OUTPUT = 0
OUTPUT_COUNT = 4
COIL_BARRIER_GATE = 0

# --- Global State Variables ---
client = None
prev_values = [None] * INPUT_COUNT
running = True
read_interval = 0.1  # <-- PERBAIKAN: Interval Modbus dipercepat agar tombol sangat responsif (100ms)
lock = threading.Lock()
prev_button_value = None
last_print_time = 0  # <-- Variabel baru untuk Cooldown Anti-Spam Printer

# Global variable Hardware
serial_emoney = None
serial_rfid = None
serial_qr = None

PRINTER_VENDOR = None
PRINTER_PRODUCT = None
PRINTER_IN_EP = None
PRINTER_OUT_EP = None

ip_address = '127.0.0.1'
vehicle_detected = False
is_busy = False
main_widget = None
transaction_successful = False
welcome_text = os.getenv("WELCOME_TEXT")
# --- Akhir Global State Variables ---


def print_to_oled(row_one='', row_two='', row_three=''):
    global ip_address
    """Fungsi helper terpusat untuk logging & OLED."""
    logging.info(row_one)
    oled_handler.print_oled(ip_address, row_one, row_two, row_three)


def connect():
    """Fungsi untuk koneksi Modbus"""
    global client
    with lock:
        if client.connect():
            print(f"✅ Connected to {HOST}:{PORT}")
            return True
        else:
            print(f"❌ Failed to connect to {HOST}:{PORT}")
            return False


def disconnect():
    """Fungsi untuk diskoneksi"""
    global running, client
    running = False
    with lock:
        if client:
            client.close()
            print("\n🔌 Connection closed")


def write_coil(address, state):
    """Fungsi untuk menulis coil relay Modbus"""
    try:
        with lock:
            result = client.write_coil(
                address=COIL_ADDRESS_OUTPUT + address,
                value=bool(state),
                slave=SLAVE_ID_OUTPUT
            )
        if not result.isError():
            print(f"✅ Coil {address} set to {'ON' if state else 'OFF'}")
            return True
        else:
            print(f"❌ Write error: {result}")
            return False
    except Exception as e:
        print(f"❌ Write exception: {e}")
        return False


def process_inputs_loop():
    """
    Loop tunggal untuk membaca SEMUA input (loop sensor DAN tombol)
    dari SLAVE_ID_INPUT.
    """
    global vehicle_detected, prev_button_value, is_busy, main_widget, last_print_time
    global serial_emoney, serial_rfid, serial_qr, transaction_successful

    while running:
        try:
            response = None
            with lock:  # Lock hanya untuk I/O Modbus
                response = client.read_holding_registers(
                    address=COIL_ADDRESS_INPUT,
                    count=INPUT_COUNT,
                    slave=SLAVE_ID_INPUT
                )

            if response and not response.isError():
                current_values = response.registers
                loop = current_values[REG_LOOP_SENSOR]
                button_ticket = current_values[REG_BUTTON_TICKET]

                # --- Logika 1: Deteksi Kendaraan ---
                if loop == 1:
                    with lock:
                        if not vehicle_detected:
                            sound_handler.play_vehicle_detected_sound("../assets/print_ticket.mp3")
                            print("Kendaraan terdeteksi di loop sensor")
                            print_to_oled("Vehicle detected")
                            vehicle_detected = True
                            
                            # Bersihkan buffer saat mobil baru masuk
                            try:
                                if serial_emoney and serial_emoney.is_open:
                                    serial_emoney.reset_input_buffer()
                                if serial_rfid and serial_rfid.is_open:
                                    serial_rfid.reset_input_buffer()
                                if serial_qr and serial_qr.is_open:
                                    serial_qr.reset_input_buffer()
                            except Exception as e:
                                print(f"Error membersihkan buffer serial: {e}")

                            main_widget.mode = "welcome"
                            main_widget.set_welcome_text("SILAHKAN TEMPELKAN KARTU ATAU SCAN TIKET")
                            main_widget.update()
                else:
                    if vehicle_detected:
                        print("Kendaraan meninggalkan loop sensor")
                        main_widget.mode = "welcome"
                        main_widget.set_welcome_text(os.getenv('WELCOME_TEXT').upper())
                        main_widget.update()

                        # Reset semua state transaksi saat mobil pergi
                        if is_busy:
                            print("✅ Sistem SIAP kembali (Kendaraan Pergi).")
                            print_to_oled("System ready")
                            is_busy = False
                            write_coil(COIL_BARRIER_GATE, False)
                        
                        if transaction_successful:
                            print("🔄 Mereset status transaksi (Kendaraan Pergi).")
                            transaction_successful = False

                        vehicle_detected = False

                # --- Logika 2: Deteksi Tombol Tiket (HANYA UNTUK REPRINT) ---
                # <-- PERBAIKAN: Dibuat sangat responsif tanpa syarat prev_button_value == 0
                if button_ticket == 1:
                    with lock:
                        if not vehicle_detected:
                            pass # Tombol ditekan tanpa mobil, abaikan diam-diam
                            
                        elif is_busy and transaction_successful:
                            # Gunakan Cooldown 3 detik agar tidak double print
                            current_time = time.time()
                            if current_time - last_print_time > 3.0:
                                print("🧾 Tombol ditekan. Mencetak ulang invoice...")
                                last_print_time = current_time
                                threading.Thread(target=handle_invoice_printing, daemon=True).start()

                        elif is_busy and not transaction_successful:
                            print("⏳ Tombol ditekan, tapi transaksi sedang diproses. Harap tunggu.")

                prev_button_value = button_ticket

            elif response and response.isError():
                if running:
                    print(f"❌ Read error (Input Loop): {response}")

        except ModbusIOException as e:
            if running:
                print(f"❌ Read exception (Input Loop): {e}")
        except Exception as e:
            if running:
                print(f"❌ UNEXPECTED exception (Input Loop): {e}")

        time.sleep(read_interval)


def _get_printer():
    global PRINTER_VENDOR, PRINTER_PRODUCT, PRINTER_IN_EP, PRINTER_OUT_EP
    """Helper untuk inisialisasi printer dengan fallback dan Full Endpoint."""
    try:
        # <-- PERBAIKAN: Menggunakan Endpoints (IN/OUT)
        printer = Usb(
            PRINTER_VENDOR,
            PRINTER_PRODUCT,
            in_ep=PRINTER_IN_EP,
            out_ep=PRINTER_OUT_EP,
            timeout=5000,
            profile="TM-T88III"
        )
        printer.open()
        return printer
    except Exception as e:
        print(f"Error initializing printer (utama): {str(e)}")
        try:
            printer = Usb(0x0483, 0x5743, timeout=5000, profile="TM-T88III")
            printer.open()
            print("Fallback printer initialized.")
            return printer
        except Exception as e2:
            print(f"❌ GAGAL: Fallback printer juga gagal: {str(e2)}")
            return None


def handle_invoice_printing():
    """Mencetak ulang struk/invoice dari file transaksi aktif."""
    print("🧾 Memulai proses cetak invoice...")
    printer = None
    try:
        active_file = os.getenv('ACTIVE_TRANSACTION_FILE')
        if not active_file or not os.path.exists(active_file):
            print("❌ GAGAL: File transaksi aktif tidak ditemukan. Tidak bisa cetak.")
            return

        with open(active_file, "r") as file:
            transaction_data = json.load(file)

        print(f"Data untuk invoice: {json.dumps(transaction_data)}")

        printer = _get_printer() 
        if not printer:
            print("❌ GAGAL: Tidak dapat terhubung ke printer.")
            return

        # --- LOGIKA CETAK ---
        printer.set(align='center', font='b', width=2, height=2)
        printer.text("STRUK PARKIR\n")
        printer.textln(os.getenv("LABEL_UP"))
        printer.set(align='left', font='a', width=1, height=1)
        printer.text("-" * 32 + "\n")

        price = int(float(transaction_data.get('total_price', 0) or 0))
        
        printer.text(f"ID  : {transaction_data.get('ticket_code', '-')}\n")
        printer.text(f"Gate  : {transaction_data.get('device_name', '-')}\n")
        printer.text(f"Masuk  : {transaction_data.get('start_time', '-')}\n")
        printer.text(f"Keluar  : {transaction_data.get('end_time', '-')}\n")
        printer.text(f"Plat Nmr: {transaction_data.get('plat', '-')}\n")
        printer.text(f"Harga: Rp {price:,.0f}\n".replace(",", "."))

        if transaction_data.get('card_number'):
            printer.text(f"Kartu  : {transaction_data.get('card_number')}\n")
            printer.text(f"Tipe   : {transaction_data.get('card_type', '-')}\n")
            printer.text(f"Sisa Saldo   : {transaction_data.get('balance', '-')}\n")

        printer.text("-" * 32 + "\n")
        printer.set(align='left', font='b', width=2, height=2)
        printer.set(align='center', font='a', width=1, height=1)
        printer.textln(os.getenv("LABEL_DOWN"))
        printer.cut()
        print("✅ Invoice Selesai Dicetak.")

    except ImportError:
        print("❌ GAGAL: Library 'escpos' tidak ditemukan.")
    except Exception as e:
        print(f"❌ Error saat proses cetak invoice: {e}")
    finally:
        if printer:
            printer.close()
        print("Proses cetak selesai. Sistem tetap SIBUK menunggu kendaraan pergi.")


def handle_qris_printing(virtual_code):
    """Mencetak barcode qris."""
    print("🧾 Memulai proses cetak qris...")
    printer = None
    try:
        print(f"Data untuk qris: {virtual_code}", "Process print qris")

        printer = _get_printer() 
        if not printer:
            print("❌ GAGAL: Tidak dapat terhubung ke printer.")
            return

        # --- LOGIKA CETAK ---
        printer.set(align='center', font='b', width=2, height=2)
        printer.text("QRIS PEMBAYARAN PARKIR\n")
        printer.textln(os.getenv("LABEL_UP"))
        printer.set(align='center', font='a', width=1, height=1)
        printer.text("-" * 32 + "\n")
        
        printer.qr(str(virtual_code), size=8)

        printer.text("-" * 32 + "\n")
        printer.text(f"Silahkan lakukan pembayaran melalui QRIS.\n")
        printer.text(f"Setelah berhasil\n Scan ulang tiket parkir anda.\n\n")

        printer.set(align='center', font='a', width=1, height=1)
        printer.textln(os.getenv("LABEL_DOWN"))
        printer.cut()
        print("✅ QRIS Selesai Dicetak.", "Success print qris")

    except ImportError:
        print("❌ GAGAL: Library 'escpos' tidak ditemukan.")
    except Exception as e:
        print(f"❌ Error saat proses cetak qris: {e}")
    finally:
        if printer:
            printer.close()
        print("Proses cetak selesai. Sistem tetap SIBUK menunggu kendaraan pergi.")


def handle_payment_loop(ip_address):
    """
    Loop khusus untuk menangani percobaan pemotongan saldo E-Money.
    """
    global vehicle_detected, serial_emoney, main_widget
    
    logging.info("Memasuki alur pembayaran e-money...")
    payment_attempts = 0
    MAX_ATTEMPTS = 2

    # --- PERBAIKAN: Penanganan Transisi Hardware E-Money ---
    logging.info("Menyiapkan reader E-Money untuk pemotongan...")
    
    # Bersihkan buffer dari sisa command check_balance
    if serial_emoney and serial_emoney.is_open:
        serial_emoney.reset_input_buffer()
        serial_emoney.reset_output_buffer()
    
    # Beri jeda napas untuk reader mereset state internalnya (cegah Timeout pertama)
    time.sleep(1.0) 
    # --------------------------------------------------------

    # Ambil data transaksi dari file (dibutuhkan untuk API update translog)
    try:
        with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "r") as file:
            transaction_data = json.load(file)
    except Exception as e:
        print(f"Gagal baca file transaksi di payment loop: {e}")
        return False 

    while payment_attempts < MAX_ATTEMPTS:
        # Safety check: jika mobil pergi tiba-tiba saat proses
        if not vehicle_detected:
            print("Kendaraan pergi saat proses pembayaran. Transaksi dibatalkan.")
            serial_handler.send_cancel_command(serial_emoney)
            
            if os.path.exists(os.getenv('ACTIVE_TRANSACTION_FILE')):
                os.remove(os.getenv('ACTIVE_TRANSACTION_FILE'))

            main_widget.set_welcome_text("TRANSAKSI DIBATALKAN")
            main_widget.update()
            sound_handler.play_vehicle_detected_sound("../assets/cancel.mp3")
            time.sleep(2)
            
            main_widget.set_welcome_text(os.getenv('WELCOME_TEXT'))
            main_widget.update()
            return False 

        logging.info(f'Mencoba potong saldo... (Percobaan ke-{payment_attempts + 1})')
        
        # Bersihkan buffer sebelum menembak potong
        if serial_emoney and serial_emoney.is_open:
            serial_emoney.reset_input_buffer()
            
        response = attempt_deduction(serial_emoney)

        if response and response.get('success'):
            # --- PEMBAYARAN SUKSES ---
            print(f"Pembayaran berhasil: {response}")
            card_data = response.get("data", {})

            # Gabungkan data kartu ke data transaksi
            transaction_data.update(card_data)

            # Tulis kembali data lengkap ke file
            with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "w") as file:
                json.dump(transaction_data, file, indent=4)
            
            # --- PERBAIKAN: Mencegah Error 500 Array to String Laravel ---
            translog_str = response.get("translog", "")
            plate_str = response.get("plate", "")
            
            success, response_msg = update_translog(
                transaction_data, translog_str, card_data, plate_str)
            if success:
                print("Success update log")
            # -------------------------------------------------------------

            card_type = card_data.get("card_type", "E-Money")
            card_number = card_data.get("card_number", "")
            balance = card_data.get("balance", 0)
            text_info_payment = f"{card_type} | {card_number} | Rp. {balance:,.0f}".replace(",", ".")

            write_coil(COIL_BARRIER_GATE, True)
            sound_handler.play_vehicle_detected_sound(
                "../assets/please_enter.mp3")
            main_widget.mode = "welcome"
            main_widget.set_welcome_text(text_info_payment.upper())
            main_widget.update()

            return True 

        elif response and response.get("message") != "No card detected":
            # --- PEMBAYARAN GAGAL (Timeout atau Kartu Salah) ---
            payment_attempts += 1
            print(f"Gagal potong saldo: {response.get('message')}")

            remaining_attempts = MAX_ATTEMPTS - payment_attempts
            error_message = response.get('message', 'GAGAL').upper()

            if remaining_attempts > 0:
                display_text = f"{error_message}\nSISA {remaining_attempts} PERCOBAAN"
                print(display_text)
                
                main_widget.mode = "welcome"
                main_widget.set_welcome_text(display_text)
                main_widget.update()
                time.sleep(1.5) # Beri waktu user baca error

                # Tampilkan lagi layar instruksi nempel
                main_widget.mode = "payment"
                main_widget.set_welcome_text("PROSES... JANGAN LEPASKAN KARTU")
                main_widget.update()
                time.sleep(0.5)
            else:
                display_text = "TRANSAKSI DIBATALKAN\nBATAS PERCOBAAN HABIS"
                print(display_text, "Cancelled transaction")
                main_widget.mode = "welcome"
                main_widget.set_welcome_text(display_text)
                main_widget.update()
                time.sleep(2) 

        time.sleep(0.2) 

    # --- GAGAL (Loop Limit Selesai) ---
    print("Batas percobaan pembayaran tercapai. Mengirim perintah batal ke reader.")
    serial_handler.send_cancel_command(serial_emoney)
    sound_handler.play_vehicle_detected_sound("../assets/cancel.mp3")

    if os.path.exists(os.getenv('ACTIVE_TRANSACTION_FILE')):
        os.remove(os.getenv('ACTIVE_TRANSACTION_FILE'))

    return False


def emoney_loop():
    global is_busy, vehicle_detected, serial_emoney, transaction_successful, main_widget, ip_address

    serial_emoney = None
    emoney_port = os.getenv('SERIAL_PORT')
    emoney_baudrate = os.getenv('BAUDRATE')
    
    while running:
        try:
            # 1. Cek Koneksi
            if not serial_emoney or not serial_emoney.is_open:
                try:
                    serial_emoney = serial.Serial(
                        emoney_port, emoney_baudrate, timeout=1)
                    print("✅ Emoney reader connected")
                    print_to_oled("Emoney connected")
                except serial.SerialException as e:
                    print(f"❌ Emoney reader not connected: {e}. Retrying in 3s...")
                    serial_emoney = None
                    time.sleep(3)
                    continue

            # 2. Cek vehicle (ringan)
            if not vehicle_detected:
                time.sleep(0.05)
                continue

            # 3. Cek Sistem Sibuk (Lock)
            with lock:
                if is_busy:
                    time.sleep(0.1) 
                    continue
            
            # 4. Polling Check Balance
            success_read, card_data, serial_emoney = serial_handler.check_balance(serial_emoney)

            if not success_read:
                time.sleep(0.1)
                continue

            # 6. KARTU TERDETEKSI!
            transaction_successful = False 
            try:
                with lock:
                    if is_busy:
                        print("❌ E-Money dapat kartu, tapi sistem keburu SIBUK. Abaikan.")
                        continue 
                    
                    is_busy = True
                    print("Sistem SIBUK oleh E-Money (setelah kartu terdeteksi).")
                    print_to_oled("Process emoney")

                # 8. Lanjutkan Proses Validasi
                card_number = card_data.get('card_number')
                if not card_number:
                    raise ValueError("Tidak dapat nomor kartu")

                print(f"From check balance: {json.dumps(card_data)}")

                main_widget.mode = "welcome"
                main_widget.set_welcome_text(f"VALIDATE: {card_number}".upper())
                main_widget.update()

                success_val, response = validate_emoney(card_number)
                print(f"validate emoney: {response}")

                if not success_val:
                    raise ValueError(response.get("message", "Validasi E-Money Gagal"))

                # Simpan data
                with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "w") as file:
                    json.dump(response, file, indent=4)

                nameCSV = str(response.get('ticket_code')) + ".tyto"
                with open(nameCSV, 'w') as f:
                    f.write(response.get('ticket_code') + "\n")

                if response.get("status_gate") == "payed":
                    print("Status: Sudah Lunas. Buka palang.", "Gate opened")
                    write_coil(COIL_BARRIER_GATE, True)
                    sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
                    main_widget.set_welcome_text(f"LUNAS: {card_number}".upper())
                    main_widget.update()
                    update_translog(response, None, None, None)
                    transaction_successful = True 

                elif response.get("status_gate") == "generated":
                    total_price = int(response.get('total_price') or 0)
                    payment_data = {
                        "Ticket Code": response.get('ticket_code'),
                        "Waktu Masuk": response.get('start_time'),
                        "Total Waktu": f"{response.get('total_time')} Jam",
                        "Total Harga": total_price,
                        "Plat Nomor": response.get('plat')
                    }
                    
                    main_widget.mode = "payment"
                    main_widget.set_payment_data(payment_data)
                    main_widget.set_vehicle_image(response.get("foto"))
                    main_widget.set_second_image(response.get("lpr_foto"))
                    main_widget.update()
                    
                    virtualCode = response.get("virtual_code")

                    if total_price == 0:
                        print("Status: Belum Lunas, Harga 0. Buka palang.", "Gate opened")
                        write_coil(COIL_BARRIER_GATE, True)
                        sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
                        main_widget.set_welcome_text(f"GRATIS: {card_number}".upper())
                        main_widget.update()
                        update_translog(response, None, None, None)
                        transaction_successful = True
                    else:
                        print(f"Status: Belum Lunas. Harga: {total_price}. Memulai loop pembayaran...")
                        main_widget.mode = "payment"
                        main_widget.set_welcome_text("TAP LAGI UNTUK BAYAR")
                        main_widget.update()
                        time.sleep(1) 
                        main_widget.set_welcome_text("PROSES... JANGAN LEPASKAN KARTU")
                        main_widget.update()
                        
                        # <-- PERBAIKAN: pass ip_address ke fungsi
                        transaction_successful = handle_payment_loop(ip_address) 
                else:
                    raise ValueError(f"Status gate tidak dikenal: {response.get('status_gate')}")

            except ValueError as ve:
                if "Tidak dapat nomor kartu" not in str(ve):
                    print(f"❌ Error memproses emoney: {ve}", "Error process emoney")
                    main_widget.mode = "welcome"
                    main_widget.set_welcome_text(str(ve).upper())
                    main_widget.update()
                    time.sleep(2)
                else:
                    print(f"Info: E-money error (diabaikan): {ve}")
                transaction_successful = False

            except Exception as e:
                print(f"❌ Error memproses emoney: {e}", "Error process emoney")
                main_widget.mode = "welcome"
                main_widget.set_welcome_text(str(e).upper())
                main_widget.update()
                time.sleep(2)
                transaction_successful = False

            finally:
                if not transaction_successful:
                    print("Sistem SIAP kembali (dari E-Money GAGAL).", "System ready")
                    write_coil(COIL_BARRIER_GATE, False)
                    is_busy = False 
                else:
                    print("Proses E-Money sukses. Sistem menunggu kendaraan pergi.")
                    write_coil(COIL_BARRIER_GATE, False)

                if serial_emoney and serial_emoney.is_open:
                    serial_emoney.reset_input_buffer()

        except serial.SerialException as se:
            print(f"❌ Emoney reader disconnect error: {se}")
            if serial_emoney:
                try: serial_emoney.close()
                except: pass
            serial_emoney = None
            time.sleep(1)
        except Exception as e:
            if running:
                print(f"Error in emoney_loop: {e}")
                time.sleep(0.5)

    if serial_emoney and serial_emoney.is_open:
        serial_emoney.close()
    print("Emoney reader connection closed.")


def rfid_loop():
    global is_busy, vehicle_detected, serial_rfid, transaction_successful

    serial_rfid = None
    rfid_port = os.getenv('SERIAL_PORT_RFID')
    gate_id = os.getenv('IDLOOP1')

    while running:
        try:
            if not serial_rfid or not serial_rfid.is_open:
                try:
                    serial_rfid = serial.Serial(rfid_port, 9600, timeout=1)
                    print("✅ RFID reader connected", "RFID Connected")
                except serial.SerialException as e:
                    print(f"❌ RFID reader not connected: {e}. Retrying in 3s...")
                    serial_rfid = None
                    time.sleep(3)
                    continue

            if not (vehicle_detected and serial_rfid.in_waiting > 0):
                time.sleep(0.1)
                continue

            should_process = False
            with lock:
                if is_busy == False and vehicle_detected == True:
                    is_busy = True 
                    should_process = True
                    print("Sistem SIBUK oleh RFID.", "Process RFID")

            if should_process:
                transaction_successful = False 
                try:
                    raw_data = serial_rfid.readline()
                    if len(raw_data) < 3:
                        raise ValueError("Data RFID tidak valid (terlalu pendek)")

                    data_rfid, success_parse = parsing_rfid(raw_data)
                    if not success_parse:
                        raise ValueError("Gagal parsing data RFID")

                    print(f"RFID Data Valid: {data_rfid}", "Validate RFID", f"{data_rfid}")
                    main_widget.mode = "welcome"
                    main_widget.set_welcome_text(f"VALIDATE RFID: {data_rfid}")
                    main_widget.update()

                    success_val, response = validate_rfid(data_rfid)

                    if success_val:
                        print("Validasi RFID Sukses. Buka palang.", "Gate opened")
                        write_coil(COIL_BARRIER_GATE, True)
                        sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
                        text = f"TERIMA KASIH: {data_rfid} / {response.get('name', '-')}"
                        main_widget.set_welcome_text(text.upper())
                        main_widget.update()
                        transaction_successful = True 
                    else:
                        raise ValueError(response.get("message", "Validasi RFID Gagal"))

                except Exception as e:
                    print(f"❌ Error memproses RFID: {e}", "Error process RFID")
                    main_widget.mode = "welcome"
                    main_widget.set_welcome_text(str(e).upper())
                    main_widget.update()
                    time.sleep(2)
                    transaction_successful = False

                finally:
                    if not transaction_successful:
                        print("Sistem SIAP kembali (dari RFID GAGAL).", "Failed RFID", "System ready")
                        write_coil(COIL_BARRIER_GATE, False)
                        is_busy = False
                    else:
                        print("Proses RFID sukses. Sistem menunggu kendaraan pergi.")
                        write_coil(COIL_BARRIER_GATE, False)

                    if serial_rfid and serial_rfid.is_open:
                        serial_rfid.reset_input_buffer()

        except serial.SerialException as se:
            print(f"❌ RFID reader disconnect error: {se}")
            if serial_rfid:
                serial_rfid.close()
            serial_rfid = None
            time.sleep(1)
        except Exception as e:
            if running:
                print(f"[RFID Error] {e}")
                time.sleep(0.5)

    if serial_rfid and serial_rfid.is_open:
        serial_rfid.close()


def parsing_rfid(data):
    try:
        data = data.decode("utf-8", errors="ignore").strip()
        if data.startswith('\x02'): data = data[1:]
        if data.endswith('\x03'): data = data[:-1]
        data = data.strip()

        if len(data) <= 1:
            return "", False
        try:
            data_integer = int(data, 16)
        except ValueError:
            print(f"Parsing RFID (ValueError): '{data}' bukan hex.")
            return "", False

        data_str = str(data_integer)[0:10]
        if len(data_str) < 10:
            data_str = data_str.zfill(10)

        print(f"RFID Data (parsed): {data_str}")
        return data_str, True
    except Exception as e:
        print(f"Unexpected parsing error: {e}")
        return "", False 


def qr_code_loop():
    global is_busy, vehicle_detected, serial_qr, transaction_successful, main_widget, ip_address

    serial_qr = None
    qr_port = os.getenv('SERIAL_PORT_QR')

    while running:
        try:
            if not serial_qr or not serial_qr.is_open:
                try:
                    serial_qr = serial.Serial(qr_port, 9600, timeout=1)
                    print("QR Code reader connected")
                except serial.SerialException as e:
                    print(f"❌ QR Code reader not connected: {e}. Retrying in 3s...")
                    serial_qr = None
                    time.sleep(3)
                    continue

            if not (vehicle_detected and serial_qr.in_waiting > 0):
                time.sleep(0.1)
                continue

            should_process = False
            with lock:
                if is_busy == False and vehicle_detected == True:
                    is_busy = True 
                    should_process = True

            if should_process:
                transaction_successful = False 
                try:
                    data_qr = serial_qr.readline().decode('utf-8').strip()
                    if not data_qr:
                        raise ValueError("Data QR kosong")

                    print(f"QR Data: {data_qr}")
                    main_widget.mode = "welcome"
                    main_widget.set_welcome_text(f"VALIDATE: {data_qr}".upper())
                    main_widget.update()

                    print_to_oled("Validate ticket", data_qr)
                    success_val, response = validate_ticket(data_qr)

                    if not success_val:
                        raise ValueError(response.get("message", "Validasi Tiket Gagal"))

                    with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "w") as file:
                        json.dump(response, file, indent=4)

                    nameCSV = str(response.get('ticket_code')) + ".tyto"
                    with open(nameCSV, 'w') as f:
                        f.write(response.get('ticket_code') + "\n")

                    if response.get("status_gate") == "payed":
                        write_coil(COIL_BARRIER_GATE, True)
                        sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
                        update_translog(response, None, None, None)
                        print("Status: Sudah Lunas. Buka palang.")
                        print_to_oled("Gate opened")
                        transaction_successful = True 

                    elif response.get("status_gate") == "generated":
                        total_price = int(response.get('total_price') or 0)
                        payment_data = {
                            "Ticket Code": response.get('ticket_code'),
                            "Waktu Masuk": response.get('start_time'),
                            "Total Waktu": f"{response.get('total_time')} Jam",
                            "Total Harga": total_price,
                            "Plat Nomor": response.get('plat')
                        }

                        main_widget.mode = "payment"
                        main_widget.set_payment_data(payment_data)
                        main_widget.set_vehicle_image(response.get("foto"))
                        main_widget.set_second_image(response.get("lpr_foto"))
                        main_widget.update()

                        virtualCode = response.get("virtual_code")

                        if total_price == 0:
                            write_coil(COIL_BARRIER_GATE, True)
                            sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
                            update_translog(response, None, None, None)
                            print("Status: Belum Lunas, Harga 0. Buka palang.")
                            print_to_oled("Gate opened")
                            transaction_successful = True 
                        else:
                            if virtualCode != False:
                                print(virtualCode)
                                handle_qris_printing(virtualCode)
                            
                            print(f"Status: Belum Lunas. Harga: {total_price}. Menunggu pembayaran...")
                            main_widget.set_welcome_text("SILAHKAN TAP KARTU E-MONEY UNTUK BAYAR")
                            main_widget.update()
                            
                            # <-- PERBAIKAN: pass ip_address ke fungsi
                            transaction_successful = handle_payment_loop(ip_address) 

                    else:
                        raise ValueError(f"Status gate tidak dikenal: {response.get('status_gate')}")

                except Exception as e:
                    print(f"❌ Error memproses QR Code: {e}")
                    main_widget.mode = "welcome"
                    main_widget.set_welcome_text(str(e).upper())
                    main_widget.update()
                    print_to_oled("Error QR Code")
                    time.sleep(2)
                    transaction_successful = False 

                finally:
                    if not transaction_successful:
                        print("Sistem SIAP kembali (dari QR Code GAGAL).")
                        write_coil(COIL_BARRIER_GATE, False)
                        is_busy = False
                    else:
                        print("Proses QR Code sukses. Sistem menunggu kendaraan pergi atau pembayaran.")
                        write_coil(COIL_BARRIER_GATE, False)

                    if serial_qr:
                        serial_qr.reset_input_buffer()

        except serial.SerialException as se:
            print(f"❌ QR Code reader disconnect error: {se}")
            if serial_qr:
                serial_qr.close()
            serial_qr = None
            time.sleep(1)
        except Exception as e:
            if running:
                print(f"[QR Code Error] {e}")
                time.sleep(0.5)


def _get_removable_drives():
    print("Memindai drive removable (flash disk)...")
    found_drives = []
    try:
        partitions = psutil.disk_partitions()
        psutil_drives = [p.mountpoint for p in partitions if 'removable' in p.opts.lower()]
        if psutil_drives:
            found_drives.extend(psutil_drives)
    except Exception as e:
        print(f"❌ Error saat cek psutil: {e}")

    if platform.system() == "Linux":
        raspi_mount_path = "/media/pi"
        if os.path.exists(raspi_mount_path):
            try:
                linux_drives = [
                    os.path.join(raspi_mount_path, d)
                    for d in os.listdir(raspi_mount_path)
                    if os.path.isdir(os.path.join(raspi_mount_path, d))
                ]
                if linux_drives:
                    found_drives.extend(linux_drives)
            except Exception as e:
                print(f"❌ Error saat cek path /media/pi: {e}")

    final_drives = list(set(found_drives))
    return final_drives


def setup_from_flash_drive(project_directory=".", assets_folder="assets"):
    print(f"\n🚀 Memulai setup dari flash disk...")
    found_drives = _get_removable_drives()
    if not found_drives:
        return False 

    drive_path = None
    project_env_path = os.path.join(project_directory, ".env")

    for drive in found_drives:
        drive_env_path = os.path.join(drive, ".env")
        if os.path.exists(drive_env_path):
            print(f"✅ File .env ditemukan di: {drive}")
            drive_path = drive 
            break 

    if drive_path is None:
        return False

    try:
        shutil.copy2(drive_env_path, project_env_path)
        print(f"✅ BERHASIL: File .env disalin ke {project_env_path}")
    except Exception as e:
        print(f"❌ GAGAL: Tidak dapat menyalin .env. Error: {e}")
        return False

    success = load_dotenv(dotenv_path=project_env_path, override=True)
    if not success:
        return True

    background_filename = os.getenv('BACKGROUND_IMAGE')
    if not background_filename:
        return True

    drive_asset_path = os.path.join(drive_path, background_filename)
    project_assets_dir = os.path.join(project_directory, assets_folder)
    project_asset_path = os.path.join(project_assets_dir, background_filename)

    try:
        os.makedirs(project_assets_dir, exist_ok=True)
    except:
        return True

    if not os.path.exists(drive_asset_path):
        return True

    try:
        shutil.copy2(drive_asset_path, project_asset_path)
        print(f"✅ BERHASIL: File '{background_filename}' disalin")
    except Exception as e:
        print(f"❌ GAGAL: Tidak dapat menyalin '{background_filename}'. Error: {e}")

    return True 


def get_local_ip():
    global ip_address
    try:
        proc = subprocess.Popen(
            ["hostname", "-I"], stdout=subprocess.PIPE, universal_newlines=True)
        out, _ = proc.communicate()
        ip_address = out.split(' ')[0]
        print(f"Raspberry Pi IP: {ip_address}")
        logging.info(f"Raspberry PI IP: {ip_address}")
        return ip_address
    except Exception as e:
        ip_address = "Unknown"
        return ip_address

def qris_check_loop():
    global is_busy, vehicle_detected, running, lock, transaction_successful
    
    server = os.getenv('SERVER')
    gate_id = os.getenv('IDLOOP1')
    
    if not server or not gate_id:
        print("Server null")
        return
        
    url = f"{server}/gate/open_qris?gate_id={gate_id}"
    url_close = f"{server}/gate/close_qris?gate_id={gate_id}"

    while running:
        try:
            with lock:
                if not vehicle_detected or is_busy:
                    time.sleep(0.5) 
                    continue

            response = requests.get(url, timeout=1) 
            if response.status_code == 200:
                data = response.json()
                if data.get("status") == "success":
                    with lock:
                        if is_busy: continue 
                        is_busy = True
                        transaction_successful = True 

                    write_coil(COIL_BARRIER_GATE, True)
                    time.sleep(1)
                    write_coil(COIL_BARRIER_GATE, False)
                    
                    requests.get(url_close, timeout=3)
            else:
                time.sleep(1) 

        except requests.exceptions.Timeout:
            time.sleep(1)
        except requests.exceptions.RequestException:
            time.sleep(1) 
        except Exception:
            time.sleep(1)


def main():
    global main_widget, serial_emoney, client, ip_address
    global PRINTER_VENDOR, PRINTER_PRODUCT, PRINTER_IN_EP, PRINTER_OUT_EP

    logging.getLogger().setLevel(logging.INFO)
    get_local_ip()

    try:
        if setup_from_flash_drive():
            print("\nSetup dari flash disk selesai.")
        else:
            print("\nSetup dari flash disk GAGAL. Program mungkin tidak berjalan normal.")
            
        HOST = os.getenv('ETH_HOST', '192.168.0.7')
        PORT = int(os.getenv('ETH_PORT', 502))

        vendor_str = os.getenv('PRINTER_VENDOR')
        product_str = os.getenv('PRINTER_PRODUCT')
        in_ep_str = os.getenv('PRINTER_IN_EP') 
        out_ep_str = os.getenv('PRINTER_OUT_EP') 
        
        try:
            PRINTER_VENDOR = int(vendor_str, 16) if vendor_str else None
            PRINTER_PRODUCT = int(product_str, 16) if product_str else None
            PRINTER_IN_EP = int(in_ep_str, 16) if in_ep_str else None
            PRINTER_OUT_EP = int(out_ep_str, 16) if out_ep_str else None
            print(f"Printer Config: VENDOR={PRINTER_VENDOR}, PRODUCT={PRINTER_PRODUCT}")
        except (ValueError, TypeError) as e:
            PRINTER_VENDOR, PRINTER_PRODUCT, PRINTER_IN_EP, PRINTER_OUT_EP = None, None, None, None

        client = ModbusTcpClient(
            host=HOST,
            port=PORT,
            framer=FramerType.RTU,
            timeout=TIMEOUT,
            retries=1
        )

        sound_handler.setup_sound()
        oled_handler.setup_oled()
        main_widget = ui.show_ui()
        serial_handler.initialize_device()

        try:
            temp_serial = serial.Serial(
                os.getenv('SERIAL_PORT'), os.getenv("SERIAL_BAUDRATE"), timeout=1)
            serial_handler.send_cancel_command(temp_serial)
            temp_serial.close()
            print("Perintah Batal terkirim ke E-Money reader saat startup.")
        except Exception as e:
            print(f"Gagal mengirim perintah Batal saat startup: {e}")

        if connect():
            threading.Thread(target=emoney_loop, daemon=True).start()
            threading.Thread(target=rfid_loop, daemon=True).start()
            threading.Thread(target=qr_code_loop, daemon=True).start()
            threading.Thread(target=process_inputs_loop, daemon=True).start()
            threading.Thread(target=qris_check_loop, daemon=True).start()

            print("🚀 Sistem Gerbang Keluar Berjalan.")
            ui.app.exec_()

    except KeyboardInterrupt:
        print("\n🛑 Menjalankan shutdown...")
    except Exception as e:
        print(f"\n❌ Main thread error: {e}")
    finally:
        disconnect()
    print("Program selesai")


if __name__ == "__main__":
    main()
