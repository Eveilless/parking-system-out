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
from pymodbus.client import ModbusTcpClient
from pymodbus import FramerType
from pymodbus.exceptions import ModbusIOException
from escpos.printer import Usb
from dotenv import load_dotenv
from transaction import validate_ticket, validate_emoney, validate_rfid, update_translog, attempt_deduction
from handlers import sound_handler, serial_handler

# Modbus server configuration
HOST = '192.168.0.7'
PORT = 502
TIMEOUT = 3

# Modbus parameters for input registers
SLAVE_ID_INPUT = 1
COIL_ADDRESS_INPUT = 0x0081
INPUT_COUNT = 8

# Modbus parameters for output coils
SLAVE_ID_OUTPUT = 2
COIL_ADDRESS_OUTPUT = 0
OUTPUT_COUNT = 4

# --- Global State Variables (Pengganti 'self') ---
# Variabel-variabel ini sekarang 'global'
client = ModbusTcpClient(
    host=HOST,
    port=PORT,
    framer=FramerType.RTU,
    timeout=TIMEOUT,
    retries=1
)
prev_values = [None] * INPUT_COUNT
running = True
read_interval = 0.5  # 1 detik untuk RTU over TCP
lock = threading.Lock()
prev_button_value = None

# Global variable
serial_emoney = None
serial_rfid = None
serial_qr = None

vehicle_detected = False
is_busy = False
main_widget = None
transaction_successful = False
welcome_text = os.getenv(
    "WELCOME_TEXT", "SELAMAT DATANG DI TAZAKA PARKING SYSTEM")
# --- Akhir Global State Variables ---


def connect():
    """Fungsi untuk koneksi (pengganti method connect)"""
    # Mengunci koneksi untuk thread-safety
    with lock:
        if client.connect():
            print(f"✅ Connected to {HOST}:{PORT}")
            return True
        else:
            print(f"❌ Failed to connect to {HOST}:{PORT}")
            return False


def disconnect():
    """Fungsi untuk diskoneksi (pengganti method disconnect)"""
    global running  # Kita perlu 'global' untuk mengubah nilainya
    running = False

    # Mengunci diskoneksi untuk thread-safety
    with lock:
        if client:
            client.close()
            print("\n🔌 Connection closed")  # Pindah baris baru untuk kejelasan


def write_coil(address, state):
    """Fungsi untuk menulis coil (pengganti method write_coil)"""
    try:
        # --- Gunakan Lock untuk mengamankan penulisan ---
        with lock:
            result = client.write_coil(
                address=COIL_ADDRESS_OUTPUT + address,
                value=bool(state),
                device_id=SLAVE_ID_OUTPUT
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
    global vehicle_detected, prev_button_value, is_busy, main_widget, serial_emoney, serial_rfid, serial_qr, transaction_successful

    while running:
        try:
            response = None
            with lock:
                response = client.read_holding_registers(
                    address=COIL_ADDRESS_INPUT,
                    count=INPUT_COUNT,
                    device_id=SLAVE_ID_INPUT
                )

            if response and not response.isError():
                current_values = response.registers

                # --- Logika 1: Deteksi Kendaraan ---
                loop = current_values[2]  # Asumsi loop di index 2

                if loop == 1:
                    if not vehicle_detected:
                        print("🚗 Kendaraan terdeteksi di loop sensor")
                        sound_handler.play_vehicle_detected_sound(
                            "../assets/print_ticket.mp3")
                        vehicle_detected = True
                        try:
                            if serial_emoney and serial_emoney.is_open:
                                print("Membersihkan buffer E-Money...")
                                serial_emoney.reset_input_buffer()
                            if serial_rfid and serial_rfid.is_open:
                                print("Membersihkan buffer RFID...")
                                serial_rfid.reset_input_buffer()
                            if serial_qr and serial_qr.is_open:
                                print("Membersihkan buffer QR Code...")
                                serial_qr.reset_input_buffer()
                        except Exception as e:
                            print(f"Error membersihkan buffer serial: {e}")
                        main_widget.mode = "welcome"
                        main_widget.set_welcome_text(
                            "silahkan tempelkan kartu atau scan tiket".upper())
                        main_widget.update()

                else:
                    if vehicle_detected:
                        print("⚪ Kendaraan meninggalkan loop sensor")
                        main_widget.mode = "welcome"
                        main_widget.set_welcome_text(welcome_text.upper())
                        main_widget.update()
                        if is_busy:
                            print("✅ Sistem SIAP kembali (Kendaraan Pergi).")
                            is_busy = False

                        if transaction_successful:
                            print("🔄 Mereset status transaksi (Kendaraan Pergi).")
                            transaction_successful = False

                    vehicle_detected = False

                # --- Logika 2: Deteksi Tombol Tiket ---
                button_ticket = current_values[0]  # Asumsi tombol di index 0

                # Cek HANYA saat tombol DITEKAN (transisi 0 -> 1)
                if prev_button_value is not None and prev_button_value == 0 and button_ticket == 1:
                    if not vehicle_detected:
                        # Skenario 1: Tombol ditekan TAPI tidak ada kendaraan
                        print(
                            "❌ Tombol ditekan, tapi tidak ada kendaraan. Abaikan.")
                    elif is_busy == True and transaction_successful == True:
                        print(
                            "Sistem SIBUK oleh Tombol Tiket (Printing Invoice).")
                        threading.Thread(
                            target=handle_invoice_printing, daemon=True).start()

                    if vehicle_detected:
                        # --- KUNCI SISTEM ---
                        is_busy = True
                        print("Sistem SIBUK oleh Tombol Tiket.")
                        # Jalankan proses di thread baru agar loop ini tidak macet
                        threading.Thread(
                            target=handle_invoice_printing, daemon=True).start()
                    else:
                        # Tombol ditekan TAPI tidak ada kendaraan
                        print(
                            "❌ Tombol ditekan, tapi tidak ada kendaraan. Abaikan.")
                        # Mungkin putar suara "silahkan maju"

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


def handle_invoice_printing():
    print("🧾 Tombol tiket ditekan (Mode: Cetak Invoice)")

    try:
        # 1. Baca data transaksi dari file
        active_file = os.getenv('ACTIVE_TRANSACTION_FILE')
        if not active_file or not os.path.exists(active_file):
            print("❌ GAGAL: File transaksi aktif tidak ditemukan. Tidak bisa cetak.")
            # Mungkin putar suara error?
            return  # Keluar dari thread

        with open(active_file, "r") as file:
            transaction_data = json.load(file)

        print(f"Data untuk invoice: {json.dumps(transaction_data)}")

        p = Usb()

        # --- LOGIKA CETAK (CONTOH) ---
        p.set(align='center', text_type='B', width=2, height=2)
        p.text("STRUK PARKIR\n")
        p.set(align='left', text_type='A', width=1, height=1)
        p.text("-" * 32 + "\n")  # Sesuaikan lebar kertas

        p.text(f"Tiket  : {transaction_data.get('ticket_code', '-')}\n")
        p.text(f"Plat Nmr: {transaction_data.get('plat', '-')}\n")
        p.text(f"Masuk  : {transaction_data.get('start_time', '-')}\n")

        # Info pembayaran (jika ada)
        if transaction_data.get('card_number'):
            p.text(f"Kartu  : {transaction_data.get('card_number')}\n")
            p.text(f"Tipe   : {transaction_data.get('card_type', '-')}\n")

        p.text("-" * 32 + "\n")

        # Format harga
        price = transaction_data.get('total_price', 0)
        p.set(align='left', text_type='B', width=2, height=2)
        p.text(f"TOTAL: Rp {price:,.0f}\n".replace(",", "."))

        p.set(align='center', text_type='A', width=1, height=1)
        p.text("\nTerima Kasih\n")

        p.cut()
        p.close()

        print("✅ Invoice Selesai Dicetak.")

    except ImportError:
        print("❌ GAGAL: Library 'escpos' tidak ditemukan. (Jalankan: pip install python-escpos)")
    except Exception as e:
        print(f"❌ Error saat proses cetak invoice: {e}")
        print("   (Pastikan VID/PID printer sudah benar dan printer menyala)")
    finally:
        # PENTING:
        # 'is_busy' JANGAN dilepas di sini.
        # Biarkan 'is_busy' tetap True sampai mobil pergi,
        # agar user tidak bisa tap/scan/cetak lagi.
        # 'is_busy' akan di-reset oleh process_inputs_loop (Langkah 1).
        print("Proses cetak selesai. Sistem tetap SIBUK menunggu kendaraan pergi.")


def emoney_loop():
    global is_busy, vehicle_detected, serial_emoney, transaction_successful

    try:
        serial_emoney = serial.Serial(
            os.getenv('SERIAL_PORT'), 38400, timeout=1)
        print("✅ Emoney reader connected")
    except serial.SerialException as e:
        print(f"❌ Emoney reader not connected: {e}")
        return

    while running:  # Gunakan 'running' agar thread bisa berhenti
        try:
            if vehicle_detected and is_busy == False:
                success, card_data, serial_emoney = serial_handler.check_balance(
                    serial_emoney)

                if success and card_data:
                    print(f"From check balance: {json.dumps(card_data)}")
                    transaction_successful = False

                    if not success:
                        if card_data:
                            transaction_successful = False
                        raise ValueError("Gagal baca kartu emoney")

                    card_number = card_data.get('card_number')
                    if not card_number:
                        transaction_successful = False  # Tidak dapat nomor kartu

                    # Bungkus dengan try...finally untuk JAMINAN unlock
                    try:
                        # --- KUNCI SISTEM ---
                        is_busy = True
                        print("Sistem SIBUK oleh E-Money.")

                        main_widget.mode = "welcome"
                        text_validate = "validate to server: " + card_number
                        main_widget.set_welcome_text(text_validate.upper())
                        main_widget.update()

                        success, response = validate_emoney(card_number)
                        print(f"validate emoney: {response}")
                        if success:
                            with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "r") as file:
                                transaction_data = json.load(file)

                            logging.info(
                                "Membaca kembali data transaksi dari file.")

                            print(
                                f"data transaction: {json.dumps(transaction_data)}")

                            print(transaction_data.get("status_gate"))

                            if transaction_data.get("status_gate") == "payed":
                                nameCSV = str(transaction_data.get(
                                    'ticket_code')) + ".tyto"
                                with open(nameCSV, 'w') as f:
                                    f.write(transaction_data.get(
                                        'ticket_code') + "\n")

                                # Open gate
                                write_coil(0, True)
                                main_widget.mode = 'welcome'
                                main_widget.set_welcome_text(
                                    f"pembayaran tidak diperlukan: {card_number}".upper())
                                main_widget.update()

                                update_translog(
                                    transaction_data, None, None, None)

                                transaction_successful = True
                            elif transaction_data.get("status_gate") == "generated":
                                nameCSV = str(transaction_data.get(
                                    'ticket_code')) + ".tyto"
                                with open(nameCSV, 'w') as f:
                                    f.write(transaction_data.get(
                                        'ticket_code') + "\n")

                                total_price = int(
                                    transaction_data.get('total_price') or 0)

                                print(f"Total price: {total_price}")
                                if total_price == 0:
                                    write_coil(0, True)
                                    main_widget.mode = 'welcome'
                                    main_widget.set_welcome_text(
                                        f"pembayaran tidak diperlukan: {card_number}".upper())
                                    main_widget.update()

                                    update_translog(
                                        transaction_data, None, None, None)
                                    # Open gate
                                    transaction_successful = True
                                else:
                                    main_widget.mode = "payment"
                                    payment_data = {
                                        "Ticket Code": transaction_data.get('ticket_code'),
                                        "Waktu Masuk": transaction_data.get('start_time'),
                                        "Total Waktu": f"{transaction_data.get('total_time')} Jam",
                                        "Total Harga": total_price,
                                        "Plat Nomor": transaction_data.get('plat')
                                    }

                                    main_widget.set_payment_data(payment_data)
                                    main_widget.set_vehicle_image(
                                        transaction_data.get("foto"))
                                    main_widget.set_welcome_text(
                                        "TRANSAKSI DITEMUKAN TAP LAGI UNTUK BAYAR")
                                    main_widget.update()

                                    time.sleep(1)
                                    logging.info(
                                        "Emonry valid, harga > 0. Masuk ke loop pembayaran.")

                                    main_widget.mode = "payment"
                                    main_widget.set_welcome_text(
                                        "PROSES PEMBAYARAN... JANGAN LEPASKAN KARTU"
                                    )
                                    main_widget.update()
                                    time.sleep(0.5)

                                    transaction_successful = handle_payment_loop()
                            else:
                                raise ValueError(response)
                        else:
                            text = f"{response} : {card_number}"
                            main_widget.mode = "welcome"
                            main_widget.set_welcome_text(text.upper())
                            main_widget.update()
                            time.sleep(2)
                    except Exception as e:
                        print(f"Error memproses emoney: {e}")

                    finally:
                        if not transaction_successful:
                            # Jika transaksi gagal (kartu jelek, dll), langsung lepas kunci
                            # agar user bisa tap ulang ATAU tekan tombol tiket.
                            print("Sistem SIAP kembali (dari E-Money GAGAL).")
                            is_busy = False
                            if vehicle_detected:
                                main_widget.mode = "welcome"
                                main_widget.set_welcome_text(
                                    "silahkan tempelkan kartu atau tekan tombol ticket".upper())
                                main_widget.update()
                        else:
                            # Jika transaksi SUKSES, JANGAN lepas kunci.
                            # Biarkan 'process_inputs_loop' yang melepasnya saat mobil pergi.
                            print(
                                "Proses E-Money sukses. Sistem menunggu kendaraan pergi.")
                        # Kosongkan buffer serial untuk hindari pembacaan ulang data yang sama
                        if serial_emoney:
                            serial_emoney.reset_input_buffer()

            time.sleep(0.05)  # Poll setiap 50ms

        except Exception as e:
            if running:
                print(f"Error in emoney_loop: {e}")
                time.sleep(0.5)

    # Tutup port serial saat loop berhenti
    if serial_emoney and serial_emoney.is_open:
        serial_emoney.close()
        print("Emoney reader connection closed.")


def process_emoney_data(data):
    try:
        if len(data) != 50:
            return None

        print("Processs emoney")

        removeHeader = data[2:]
        index = 0
        hexLRC = "00"
        hexLRC = bytes.fromhex(hexLRC)

        # Calculate LRC
        for x in range(23):
            zz = removeHeader[index:index+2]
            zz = bytes.fromhex(zz)
            zz = int.from_bytes(zz, byteorder='big', signed=False)
            hexLRC = int.from_bytes(hexLRC, byteorder='big', signed=False)

            hexLRC = hexLRC ^ zz

            hexLRC = hex(hexLRC)
            hexLRC = str(hexLRC)
            hexLRC = hexLRC[2:]
            if len(hexLRC) == 1:
                hexLRC = "0"+hexLRC
            hexLRC = bytes.fromhex(hexLRC)
            index = index+2

        hexLRC = hexLRC.hex().upper()

        print(hexLRC)

        if hexLRC == data[48:50]:
            print("LRC True")
            typeCard = data[6:8]
            if typeCard == "01":
                print("STI Luminos Card")
            elif typeCard == "02":
                print("eMoney Mandiri Card")
            elif typeCard == "03":
                print("Brizzi BRI Card")
            elif typeCard == "04":
                print("Tapcash BNI Card ")
            elif typeCard == "05":
                print("Flazz BCA Card")
            elif typeCard == "06":
                print("Jakcard DKI Card")
            elif typeCard == "07":
                print("Bank Nobu Card ")
            elif typeCard == "08":
                print("Bank Mega Card")
            elif typeCard == "FF":
                print("Type A or Mifare Card")
            else:
                print("unknown type card")

            uidCard = data[8:22]
            print("UID card")
            print(uidCard)

            dataValidity = data[22:24]
            if dataValidity == "00":
                print("Card number and card balance is invalid")
            elif dataValidity == "01":
                print("Card number is valid, but card balance is invalid")
            elif dataValidity == "02":
                print("Card balance is valid, but card number is Invalid")
            elif dataValidity == "03":
                print("Card balance and card number is valid")

            cardNo = data[24:40]
            print("Card no")
            print(cardNo)

            balance = data[40:48]
            balance = bytes.fromhex(balance)
            balance = int.from_bytes(balance, byteorder='big', signed=False)
            print("balance")
            print(balance)

        return {
            "cardType": typeCard,
            "uidCard": uidCard,
            "dataValidity": dataValidity,
            "cardNo": cardNo,
            "balance": balance,
        }

    except Exception as e:
        print(f"Error processing EMoney data: {e}")
        return None


def rfid_loop():
    global is_busy, vehicle_detected, serial_rfid, transaction_successful

    try:
        serial_rfid = serial.Serial(
            os.getenv('SERIAL_PORT_RFID'), 9600, timeout=1)
        print("✅ RFID reader connected")
    except serial.SerialException as e:
        print(f"❌ RFID reader not connected: {e}")
        return

    while running:
        try:
            if vehicle_detected and is_busy == False:
                if serial_rfid and serial_rfid.in_waiting > 0:
                    transaction_successful = False

                    try:
                        is_busy = True
                        print("Sistem SIBUK oleh RFID.")

                        raw_data = serial_rfid.readline()
                        if len(raw_data) < 3:
                            serial_rfid.flushInput()
                            serial_rfid.flushOutput()

                        data_rfid, success = parsing_rfid(raw_data)
                        if success:
                            print(f"RFID Data Valid: {data_rfid}")

                            # Handle RFID
                            main_widget.mode = "welcome"
                            main_widget.set_welcome_text(
                                f"validate rfid: {data_rfid}")
                            main_widget.update()

                            success, response = validate_rfid(
                                data_rfid, "TPIN001")
                            if success:
                                write_coil(0, True)
                                text = f"Silahkan masuk: {data_rfid} / {response.get('name', "-")}"
                                main_widget.mode = "welcome"
                                main_widget.set_welcome_text(
                                    text.upper())
                                main_widget.update()
                                transaction_successful = True  # <-- TANDAI SUKSES
                            else:
                                text = f"{response} : {data_rfid}"
                                main_widget.mode = "welcome"
                                main_widget.set_welcome_text(
                                    text.upper())
                                main_widget.update()
                        else:
                            print("Data RFID tidak valid (parsing_rfid gagal).")
                    except Exception as e:
                        print(f"Error process rfid: {e}")

                    finally:
                        if not transaction_successful:
                            # Jika transaksi gagal (parsing, validasi DB gagal, dll)
                            print("Sistem SIAP kembali (dari RFID GAGAL).")
                            is_busy = False
                        else:
                            # Jika transaksi SUKSES, JANGAN lepas kunci.
                            print(
                                "Proses RFID sukses. Sistem menunggu kendaraan pergi.")
                        # Kosongkan buffer serial untuk hindari pembacaan ulang data yang sama

                        if serial_rfid:
                            serial_rfid.reset_input_buffer()
        except Exception as e:
            if running:  # Hanya print jika tidak sedang shutdown
                print(f"[RFID Error] {e}")
                # Jika error besar terjadi di luar 'try' (mis. port dicabut)
                is_busy = False
        time.sleep(0.1)

    # Tutup port serial saat loop berhenti
    if serial_rfid and serial_rfid.is_open:
        serial_rfid.close()
        print("RFID reader connection closed.")


def parsing_rfid(data):
    try:
        data = data.decode("utf-8", errors="ignore").strip()
        # Buang STX (0x02) jika ada
        if data.startswith('\x02'):
            data = data[1:]
        # Buang ETX (0x03) jika ada
        if data.endswith('\x03'):
            data = data[:-1]

        data = data.strip()  # Bersihkan spasi/karakter tak terlihat

        if len(data) <= 1:
            return "", False
        try:
            data_integer = int(data, 16)
        except ValueError:
            print(
                f"Parsing RFID (ValueError): '{data}' bukan hex. Cek format reader.")
            return "", False

        data_str = str(data_integer)[0:10]
        if len(data_str) < 10:
            data_str = data_str.zfill(10)

        print(f"RFID Data (parsed): {data_str}")
        return data_str, True
    except (serial.SerialException, OSError) as e:
        print(f"Parsing failed")


def save_transaction(ticket_data):
    try:
        filename = "ticket_data.json"
        with open(filename, "w") as f:
            json.dump(ticket_data, f)

        nameCSV = str(ticket_data.get('ticket_code')) + ".tyto"
        with open(nameCSV, 'w') as f:
            f.write(ticket_data.get('ticket_code') + "\n")

        print(f"[Trigger] Ticket data written to {filename}")
        return True
    except Exception as e:
        print(f"[Error] Failed to write JSON: {e}")
        return False


def qr_code_loop():
    global is_busy, vehicle_detected, serial_qr, transaction_successful

    try:
        serial_qr = serial.Serial(
            os.getenv('SERIAL_PORT_QR'), 9600, timeout=1)
        print("✅ QR Code reader connected")
    except serial.SerialException as e:
        print(f"❌ QR Code reader not connected: {e}")
        return

    while running:
        try:
            if vehicle_detected and is_busy == False:
                if serial_qr and serial_qr.in_waiting > 0:
                    transaction_successful = False

                    try:
                        is_busy = True
                        print("Sistem SIBUK oleh QR Code.")

                        data_qr = serial_qr.readline().decode('utf-8').strip()
                        print(data_qr)
                        # Handle QR Code
                        main_widget.mode = "welcome"
                        main_widget.set_welcome_text(
                            f"validate ticket: {data_qr}".upper())
                        main_widget.update()

                        success, response = validate_ticket(data_qr)
                        if success:
                            if response.get("status_gate") == "payed":
                                with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "w") as file:
                                    json.dump(response, file, indent=4)

                                nameCSV = str(response.get(
                                    'ticket_code')) + ".tyto"
                                with open(nameCSV, 'w') as f:
                                    f.write(response.get('ticket_code') + "\n")

                                # Show text
                                write_coil(0, True)
                                update_translog(response, None, None, None)

                                transaction_successful = True
                            elif response.get("status_gate") == "generated":
                                with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "w") as file:
                                    json.dump(response, file, indent=4)

                                nameCSV = str(response.get(
                                    'ticket_code')) + ".tyto"
                                with open(nameCSV, 'w') as f:
                                    f.write(response.get('ticket_code') + "\n")

                                total_price = int(
                                    response.get('total_price') or 0)
                                payment_data = {
                                    "Ticket Code": response.get('ticket_code'),
                                    "Waktu Masuk": response.get('start_time'),
                                    "Total Waktu": f"{response.get('total_time')} Jam",
                                    "Total Harga": total_price,
                                    "Plat Nomor": response.get('plat')
                                }

                                main_widget.mode = "payment"
                                main_widget.set_payment_data(payment_data)
                                main_widget.set_vehicle_image(
                                    response.get("foto"))
                                main_widget.set_second_image(
                                    response.get("lpr_foto"))
                                main_widget.update()

                                # virtualCode = response.get("virtual_code")

                                # if virtualCode != False:
                                #     handle_print_qris(virtualCode)

                                if total_price == 0:
                                    write_coil(0, True)
                                    # Show text message
                                    update_translog(response, None, None, None)
                                    transaction_successful = True
                                else:
                                    logging.info(
                                        "QR valid, harga > 0. Masuk ke loop pembayaran.")
                                    print(
                                        "Ticket valid, masuk ke loop pembayaran")

                                    # main_widget.mode = "welcome"
                                    main_widget.set_welcome_text(
                                        "proses pembayaran, jangan leparkan kartu".upper())
                                    main_widget.update()

                                    transaction_successful = handle_payment_loop()
                            else:
                                raise ValueError("Ticket tidak valid")
                        else:
                            text = f"{response.get('message')} : {data_qr}"
                            main_widget.mode = "welcome"
                            main_widget.set_welcome_text(
                                text.upper())
                            main_widget.update()
                            time.sleep(1)
                    except Exception as e:
                        print(f"Error validate QR Code: {e}")

                    finally:
                        if not transaction_successful:
                            print("Sistem SIAP kembali (dari QR Code GAGAL).")
                            is_busy = False
                            main_widget.mode = 'welcome'
                            main_widget.set_welcome_text(
                                'silahkan tempelkan kartu atau scan ticket'.upper())
                            main_widget.update()
                        else:
                            print(
                                "Proses QR Code sukses. Sistem menunggu kendaraan pergi.")

                        if serial_qr:
                            serial_qr.reset_input_buffer()
        except Exception as e:
            if running:  # Hanya print jika tidak sedang shutdown
                print(f"[QR Code Error] {e}")
                # Jika error besar terjadi di luar 'try' (mis. port dicabut)
                is_busy = False
        time.sleep(0.1)


def handle_payment_loop():
    global vehicle_detected, serial_emoney
    logging.info("Memasuki alur pembayaran e-money...")

    payment_attempts = 0
    MAX_ATTEMPTS = 2
    while payment_attempts < MAX_ATTEMPTS:
        if not vehicle_detected:
            serial_handler.send_cancel_command(serial_emoney)
            ui.switch_to_welcome_mode()

            logging.warning(
                "Kendaraan pergi saat proses pembayaran. Transaksi dibatalkan.")
            print("Kendaraan pergi saat proses pembayaran")

            if os.path.exists(os.getenv('ACTIVE_TRANSACTION_FILE')):
                os.remove(os.getenv('ACTIVE_TRANSACTION_FILE'))

            main_widget.set_welcome_text("transaksi dibatalkan".upper())
            main_widget.update()

            sound_handler.play_vehicle_detected_sound("../assets/cancel.mp3")
            while pygame.mixer.music.get_busy():
                time.sleep(0.1)  # Cek status setiap 0.1 detik

            # 3. Setelah suara selesai, beri jeda singkat sebelum mengubah UI lagi
            time.sleep(0.5)

            main_widget.set_welcome_text(
                "silahkan tempelkan kartu atau scan ticket".upper())
            main_widget.update()
            return False

        logging.info(
            f'Mencoba potong saldo... (Percobaan ke-{payment_attempts + 1})')
        print(f"Mencoba potong saldo... (Percobaan ke-{payment_attempts + 1})")

        response = attempt_deduction(serial_emoney)

        if response and response.get('success'):
            logging.info(f"Pembayaran berhasil: {response}")
            card_data = response.get("data", {})

            # Ambil setiap detail dengan aman, berikan nilai default jika key tidak ada
            card_number = card_data.get("card_number", "Tidak Diketahui")
            card_type = card_data.get("card_type", "Tidak Diketahui")
            balance = card_data.get("balance", 0)

            # 2. BACA data transaksi yang sudah ada dari file
            with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "r") as file:
                transaction_data = json.load(file)

            # 3. GABUNGKAN/tambahkan detail kartu ke data transaksi
            transaction_data.update(card_data)

            # 4. TULIS KEMBALI data yang sudah lengkap ke file (overwrite)
            with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "w") as file:
                json.dump(transaction_data, file, indent=4)

            # --- PERBAIKAN 2: Memanggil fungsi non-blocking ---
            card_data = response.get("data")
            text_info_payment = f"{card_type} | {card_number} | Rp. {balance:,.0f}".replace(
                ",", ".")

            # Open gate
            write_coil(0, True)
            main_widget.mode = "welcome"
            main_widget.set_welcome_text(
                text_info_payment.upper())
            main_widget.update()

            return True

        elif response and response.get("message") != "No card detected":
            payment_attempts += 1
            logging.error(f"Gagal potong saldo: {response.get('message')}")
            print(f"Gagal potong saldo: {response.get('message')}")

            remaining_attempts = MAX_ATTEMPTS - payment_attempts
            error_message = response.get('message', 'GAGAL').upper()
            if remaining_attempts > 0:
                display_text = f"{error_message}\nSISA {remaining_attempts} PERCOBAAN"
            else:
                display_text = "TRANSAKSI DIBATALKAN\nBATAS PERCOBAAN HABIS"

            main_widget.mode = "welcome"
            main_widget.set_welcome_text(
                display_text.upper())
            main_widget.update()

            if remaining_attempts > 0:
                with open(os.getenv('ACTIVE_TRANSACTION_FILE'), "r") as file:
                    payment = json.load(file)

                total_price = int(payment.get('total_price') or 0)
                payment_data = {
                    "Ticket Code": payment.get('ticket_code'),
                    "Waktu Masuk": payment.get('start_time'),
                    "Total Waktu": f"{payment.get('total_time')} Jam",
                    "Total Harga": total_price,
                    "Plat Nomor": payment.get('plat')
                }

                main_widget.mode = "payment"
                main_widget.set_payment_data(payment_data)
                main_widget.set_vehicle_image(payment.get("foto"))
                main_widget.update()

                time.sleep(1)

                main_widget.mode = "payment"
                main_widget.set_welcome_text(
                    "proses pembayaran, jangan lepaskan kartu".upper())
                main_widget.update()
                time.sleep(0.5)

        time.sleep(0.2)

    logging.info(
        "Batas percobaan pembayaran tercapai. Mengirim perintah batal ke reader.")
    serial_handler.send_cancel_command(serial_emoney)

    sound_handler.play_vehicle_detected_sound("../assets/cancel.mp3")
    while pygame.mixer.music.get_busy():
        time.sleep(0.1)

    if os.path.exists(os.getenv('ACTIVE_TRANSACTION_FILE')):
        os.remove(os.getenv('ACTIVE_TRANSACTION_FILE'))

    ui.switch_to_welcome_mode()

    time.sleep(0.5)

    main_widget.set_welcome_text(
        "silahkan tempelkan kartu atau scan ticket".upper())
    main_widget.update()
    return False


def _get_removable_drives():
    """
    Fungsi helper internal untuk mendapatkan daftar drive 'removable'.
    Mengembalikan list path mountpoint (misal: ['E:\\', 'F:\\'])
    """
    print("Memindai drive removable (flash disk)...")
    try:
        partitions = psutil.disk_partitions()
        found_drives = [
            p.mountpoint for p in partitions if 'removable' in p.opts.lower()]

        if not found_drives:
            print("Tidak ada drive removable yang terdeteksi.")
            return []

        print(f"Drive removable terdeteksi: {found_drives}")
        return found_drives
    except Exception as e:
        print(f"❌ Error saat mengambil daftar partisi: {e}")
        return []


def setup_from_flash_drive(project_directory=".", assets_folder="assets"):
    """
    Menjalankan setup lengkap dari flash disk:
    1. Menemukan flash disk.
    2. Menyalin '.env' dari flash disk ke direktori proyek.
    3. Memuat (load) file '.env' yang baru disalin itu.
    4. Membaca var 'BACKGROUND_IMAGE' dan menyalin file aset-nya.
    """
    print(f"\n🚀 Memulai setup dari flash disk...")

    # --- Langkah 1: Temukan flash disk ---
    found_drives = _get_removable_drives()
    if not found_drives:
        return False

    # Asumsikan kita hanya menggunakan drive removable pertama yang ditemukan
    drive_path = found_drives[0]
    print(f"Menggunakan drive: {drive_path}")

    # --- Langkah 2: Salin .env dari flash disk ke proyek ---
    drive_env_path = os.path.join(drive_path, ".env")
    project_env_path = os.path.join(project_directory, ".env")

    print(f"Mencari file .env di: {drive_env_path}")
    if not os.path.exists(drive_env_path):
        print(
            f"❌ GAGAL: File .env tidak ditemukan di root flash disk ({drive_path}).")
        return False

    try:
        # Salin file .env dari flash disk ke direktori proyek
        shutil.copy2(drive_env_path, project_env_path)
        print(f"✅ BERHASIL: File .env disalin ke {project_env_path}")
    except Exception as e:
        print(f"❌ GAGAL: Tidak dapat menyalin .env. Error: {e}")
        return False

    # --- Langkah 3: Muat (load) file .env yang BARU disalin ---
    print(f"Memuat variabel dari {project_env_path}...")
    # 'override=True' akan menimpa variabel yang mungkin sudah ada
    success = load_dotenv(dotenv_path=project_env_path, override=True)

    if not success:
        print(f"⚠️ PERINGATAN: Berhasil menyalin .env, tapi gagal memuatnya.")
        # Kita anggap tetap sukses karena file .env sudah tercopy
        return True

    print("✅ Variabel lingkungan (environment) berhasil dimuat.")

    # --- Langkah 4: Salin file BACKGROUND_IMAGE ---
    background_filename = os.getenv('BACKGROUND_IMAGE')

    if not background_filename:
        print(f"⚠️ INFO: Variabel 'BACKGROUND_IMAGE' tidak ditemukan di .env.")
        return True

    print(f"Variabel 'BACKGROUND_IMAGE' ditemukan: {background_filename}")

    # Tentukan path sumber dan target untuk aset
    # Asumsi file aset (background.jpg) ada di root flash disk
    drive_asset_path = os.path.join(drive_path, background_filename)

    # Buat path untuk folder /assets di dalam proyek
    project_assets_dir = os.path.join(project_directory, assets_folder)
    project_asset_path = os.path.join(project_assets_dir, background_filename)

    try:
        # Pastikan folder /assets ada
        os.makedirs(project_assets_dir, exist_ok=True)
    except Exception as e:
        print(
            f"❌ GAGAL: Tidak dapat membuat folder assets '{project_assets_dir}'. Error: {e}")
        return True  # .env tetap berhasil, tapi aset gagal

    # Cek apakah file aset ada di flash disk
    print(f"Mencari file aset di: {drive_asset_path}")
    if not os.path.exists(drive_asset_path):
        print(
            f"❌ GAGAL: File '{background_filename}' tidak ditemukan di root flash disk.")
        return True  # .env tetap berhasil, tapi aset gagal

    # Salin file aset
    try:
        shutil.copy2(drive_asset_path, project_asset_path)
        print(
            f"✅ BERHASIL: File '{background_filename}' disalin ke {project_asset_path}")
    except Exception as e:
        print(
            f"❌ GAGAL: Tidak dapat menyalin '{background_filename}'. Error: {e}")

    return True  # Semua proses selesai


def main():
    global main_widget, serial_emoney

    try:
        if setup_from_flash_drive():
            print("\nSetup dari flash disk selesai.")
        else:
            print("\nSetup dari flash disk GAGAL. Program mungkin tidak berjalan normal.")

        sound_handler.setup_sound()
        main_widget = ui.show_ui()
        serial_handler.initialize_device()
        serial_handler.send_cancel_command(serial_emoney)

        if connect():
            threading.Thread(target=process_inputs_loop,
                             daemon=True).start()
            threading.Thread(target=emoney_loop,
                             daemon=True).start()
            # threading.Thread(target=rfid_loop,
            #                  daemon=True).start()
            threading.Thread(target=qr_code_loop,
                             daemon=True).start()

            ui.app.exec_()
            print("🚀 Modbus controller running. Tekan Ctrl+C untuk berhenti.")

            while True:
                time.sleep(1)  # Jaga main thread tetap hidup
    except KeyboardInterrupt:
        print("\n🛑 Menjalankan shutdown...")
    except Exception as e:
        print(f"\n❌ Main thread error: {e}")
    finally:
        disconnect()

    print("Program selesai")


if __name__ == "__main__":
    main()
