import os
import time
import json
import threading
import subprocess
import logging
import shutil
import utils
import RPi.GPIO as GPIO
from dotenv import load_dotenv
from os import listdir

try:
    import requests
    import serial
    import pygame
    import Adafruit_GPIO.SPI as SPI
    import Adafruit_SSD1306
    from PIL import Image, ImageDraw, ImageFont
    from escpos.printer import Usb
except ImportError as e:
    exit()

# Impor dari file lokal Anda
import config
import ui
from handlers import gpio_handler, sound_handler, serial_handler, oled_handler
from transaction import attempt_deduction, validate_rfid, validate_ticket, validate_emoney, update_translog, request_qris_payment

# =================================================================
# BAGIAN 2: GLOBAL VARIABLES & KONFIGURASI
# =================================================================

# GPIO Pins
button = 21
buttonHelp = 20
Loop1 = 16
Loop2 = 12
Buzzer = 4
R1 = 26  # Relay Gate
R2 = 19  # Relay Cadangan

# Variabel Global Utama
main_widget = None
IP_Raspi = "unknown"
last_pressed = 0
debounce_time = 0.01

lpr_is_busy = False

# Konfigurasi Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    filename='/home/pi/parking-out/parking.log',
    filemode='a'
)

# =================================================================
# BAGIAN 3: FUNGSI INISIALISASI & UTILITAS
# =================================================================


def get_raspberry_ip():
    try:
        proc = subprocess.Popen(
            ["hostname", "-I"], stdout=subprocess.PIPE, universal_newlines=True)
        out, _ = proc.communicate()
        return out.split(' ')[0]
    except Exception as e:
        logging.error(f"Gagal mendapatkan alamat IP: {e}")
        return "Unknown"


def init_serial_ports():
    serial_rfid, _ = serial_handler.init_serial(
        config.SERIAL_PORT_RFID, 9600, 0.1, "RFID")
    serial_qr, _ = serial_handler.init_serial(
        config.SERIAL_PORT_QR, 9600, 0.1, "QR Code")
    serial_emoney, _ = serial_handler.init_serial(
        config.SERIAL_PORT, config.BAUDRATE, 0.1, "Emoney")

    return serial_rfid, serial_qr, serial_emoney


def setup_gpio(pins):
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    for pin in pins:
        GPIO.setup(pin, GPIO.OUT)
        GPIO.output(pin, True)
    GPIO.setup(Loop1, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    GPIO.setup(button, GPIO.IN, pull_up_down=GPIO.PUD_UP)


# =================================================================
# BAGIAN 4: FUNGSI BANTUAN (HELPER FUNCTIONS)
# =================================================================

def reset_ui_on_error(error_message, ip_address, widget_mode, reset_to_scan=True,):
    global main_widget
    logging.error(f"Error: {error_message}")
    oled_handler.print_oled("Error", str(error_message), ip_address)
    main_widget.mode = "payment"
    main_widget.set_welcome_text(
        f"ERROR: {str(error_message)}".upper())
    main_widget.update()
    time.sleep(3)
    if reset_to_scan:
        main_widget.mode = "welcome"
        main_widget.set_welcome_text(
            "silahkan tempelkan kartu atau scan ticket".upper())
        main_widget.update()


def finalize_transaction_and_open_gate(success_message, ip_address):
    global main_widget
    GPIO.output(R1, False)
    time.sleep(1)
    GPIO.output(R1, True)

    main_widget.mode = "welcome"
    main_widget.set_welcome_text(success_message.upper())
    main_widget.update()

    sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
    oled_handler.print_oled("Success", success_message, ip_address)
    wait_for_invoice_button(ip_address)

    logging.info("Finalization complete. Waiting for vehicle to exit.")


def finalize_member_exit(success_message, ip_address):
    """
    Versi finalisasi khusus untuk member RFID, TANPA opsi cetak invoice.
    """
    global main_widget
    GPIO.output(R1, False)
    time.sleep(1)
    GPIO.output(R1, True)

    main_widget.mode = "welcome"
    main_widget.set_welcome_text(success_message.upper())
    main_widget.update()
    sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
    oled_handler.print_oled("Success", success_message, ip_address)
    logging.info("Member exit finalized. Waiting for vehicle to exit.")
# =================================================================
# BAGIAN 5: FUNGSI UTAMA (MAIN HANDLERS)
# =================================================================


def wait_for_invoice_button(ip_address):
    global last_pressed, debounce_time, button
    invoice_window_start = time.time()
    invoice_timeout = 15  # Sesuai permintaan, 15 detik
    while GPIO.input(Loop1) == GPIO.LOW:
        if time.time() - invoice_window_start > invoice_timeout:
            logging.info("Timeout menunggu tombol invoice.")
            break
        if GPIO.input(button) == GPIO.LOW:
            logging.info("Tombol invoice ditekan, mencetak...")
            success_invoice, message = handle_print_invoice()
            status = "Success" if success_invoice else f"Failed: {message}"
            oled_handler.print_oled("Print Invoice", status)
            break
        time.sleep(0.1)


def handle_print_invoice():
    if not os.path.exists(config.ACTIVE_TRANSACTION_FILE):
        logging.error(
            "File active_transaction.json tidak ditemukan untuk dicetak.")
        return False, "File not found"
    try:
        with open(config.ACTIVE_TRANSACTION_FILE, 'r') as f:
            data = json.load(f)

        p = Usb(config.PRINTER_VENDOR, config.PRINTER_PRODUCT, timeout=0,
                in_ep=config.PRINTER_IN_EP, out_ep=config.PRINTER_OUT_EP)

        p.set(align='center', bold=True, width=2, height=2)
        p.textln("INVOICE TICKET")
        p.textln(os.getenv("LABEL_UP"))
        p.ln(1)

        label_width = 13

        total_price = int(data.get('total_price') or 0)
        p.set(align='left')
        p.textln(f"{'ID':<{label_width}}: {data.get('ticket_code', '-')}")
        p.textln(f"{'Pintu':<{label_width}}: {data.get('device_name', '-')}")
        p.textln(f"{'Waktu Masuk':<{label_width}}: {data.get('start_time', '-')}")
        p.textln(f"{'Waktu Keluar':<{label_width}}: {data.get('end_time', '-')}")
        p.textln(
            f"{'Total Harga':<{label_width}}: Rp. {total_price:,.0f}".replace(
                ",", "."))
        p.textln(f"{'Plat Nomor':<{label_width}}: {data.get('plat', '-')}")
        p.textln(f"{'No Kartu':<{label_width}}: {data.get('card_number', '-')}")
        p.textln(f"{'Jenis Kartu':<{label_width}}: {data.get('card_type', '-')}")
        p.textln(
            f"{'Sisa Saldo':<{label_width}}: Rp. {data.get('balance', 0):,.0f}".replace(
                ",", "."))
        p.ln(2)

        p.set(align='center')
        p.textln(os.getenv("LABEL_DOWN"))
        p.ln(3)
        time.sleep(0.2)
        p.cut()
        p.close()
        return True, "Success"
    except Exception as e:
        logging.error(f"Gagal mencetak invoice: {e}")
        return False, str(e)


def open_gate_and_show_success(success_message, ip_address):
    """
    Fungsi ini HANYA melakukan aksi instan: buka gate dan update UI.
    Tidak ada lagi proses menunggu di sini.
    """
    global main_widget
    GPIO.output(R1, False)
    time.sleep(1)
    GPIO.output(R1, True)
    main_widget.mode = "welcome"
    main_widget.set_welcome_text(success_message.upper())
    main_widget.update()
    sound_handler.play_vehicle_detected_sound("../assets/please_enter.mp3")
    oled_handler.print_oled("Success", success_message, ip_address)
    print("Gate opened")
    logging.info("Gate opened and success message shown.")


def handle_payment_loop(ip_address):
    logging.info("Memasuki alur pembayaran e-money...")

    payment_attempts = 0
    MAX_ATTEMPTS = 2
    while payment_attempts < MAX_ATTEMPTS:
        if GPIO.input(Loop1) == GPIO.HIGH:

            serial_handler.send_cancel_command()
            ui.switch_to_welcome_mode()

            logging.warning(
                "Kendaraan pergi saat proses pembayaran. Transaksi dibatalkan.")
            if os.path.exists(config.ACTIVE_TRANSACTION_FILE):
                os.remove(config.ACTIVE_TRANSACTION_FILE)

            main_widget.set_welcome_text("TRANSAKSI DIBATALKAN")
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
        response = attempt_deduction()

        if response and response.get('success'):
            logging.info(f"Pembayaran berhasil: {response}")
            card_data = response.get("data", {})

            # Ambil setiap detail dengan aman, berikan nilai default jika key tidak ada
            card_number = card_data.get("card_number", "Tidak Diketahui")
            card_type = card_data.get("card_type", "Tidak Diketahui")
            balance = card_data.get("balance", 0)

            # 2. BACA data transaksi yang sudah ada dari file
            with open(config.ACTIVE_TRANSACTION_FILE, "r") as file:
                transaction_data = json.load(file)

            # 3. GABUNGKAN/tambahkan detail kartu ke data transaksi
            transaction_data.update(card_data)

            # 4. TULIS KEMBALI data yang sudah lengkap ke file (overwrite)
            with open(config.ACTIVE_TRANSACTION_FILE, "w") as file:
                json.dump(transaction_data, file, indent=4)

            # --- PERBAIKAN 2: Memanggil fungsi non-blocking ---
            card_data = response.get("data")
            text_info_payment = f"{card_type} | {card_number} | Rp. {balance:,.0f}".replace(
                ",", ".")

            open_gate_and_show_success(text_info_payment, ip_address)

            transaction = response.get("transaction", {})
            translog = response.get("translog", "")
            plate = response.get("plate", "")

            success, response_msg = update_translog(
                transaction, translog, card_data, plate)
            if success:
                print("Success update log")

            # Fungsi akan langsung return True, tidak terjebak lagi
            return True

        elif response and response.get("message") != "No card detected":
            payment_attempts += 1
            logging.error(f"Gagal potong saldo: {response.get('message')}")
            remaining_attempts = MAX_ATTEMPTS - payment_attempts
            error_message = response.get('message', 'GAGAL').upper()
            if remaining_attempts > 0:
                display_text = f"{error_message}\nSISA {remaining_attempts} PERCOBAAN"
                reset_ui_on_error(display_text, ip_address,
                                  "payment", reset_to_scan=False)
            else:
                display_text = "TRANSAKSI DIBATALKAN\nBATAS PERCOBAAN HABIS"
                reset_ui_on_error(display_text, ip_address,
                                  "welcome", reset_to_scan=True)

            # display_text = f"{error_message} SISA {remaining_attempts} PERCOBAAN" if remaining_attempts > 0 else "TRANSAKSI DIBATALKAN, BATAS PERCOBAAN HABIS"
            # reset_ui_on_error(display_text, ip_address,
            #                   "welcome", reset_to_scan=False)

            if remaining_attempts > 0:
                with open(config.ACTIVE_TRANSACTION_FILE, "r") as file:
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

                time.sleep(1.5)

                main_widget.mode = "payment"
                main_widget.set_welcome_text(
                    "PROSES PEMBAYARAN... JANGAN LEPASKAN KARTU"
                )
                main_widget.update()
                time.sleep(0.5)

        time.sleep(0.2)

    logging.info(
        "Batas percobaan pembayaran tercapai. Mengirim perintah batal ke reader.")
    serial_handler.send_cancel_command()

    sound_handler.play_vehicle_detected_sound("../assets/cancel.mp3")
    while pygame.mixer.music.get_busy():
        time.sleep(0.1)

    if os.path.exists(config.ACTIVE_TRANSACTION_FILE):
        os.remove(config.ACTIVE_TRANSACTION_FILE)

    ui.switch_to_welcome_mode()

    time.sleep(0.5)

    main_widget.set_welcome_text(
        "silahkan tempelkan kartu atau scan ticket".upper())
    main_widget.update()
    return False


def handle_qr(dataQR, ip_address):
    try:
        success, response = validate_ticket(dataQR)
        if not success:
            raise ValueError("Ticket tidak valid")

        if response.get("status_gate") == "payed":
            with open(config.ACTIVE_TRANSACTION_FILE, "w") as file:
                json.dump(response, file, indent=4)

            nameCSV = str(response.get('ticket_code')) + ".tyto"
            with open(nameCSV, 'w') as f:
                f.write(response.get('ticket_code') + "\n")

            update_translog(response, None, None, None)
            finalize_transaction_and_open_gate("Selamat Jalan", ip_address)

            return True
        elif response.get("status_gate") == "generated":
            with open(config.ACTIVE_TRANSACTION_FILE, "w") as file:
                json.dump(response, file, indent=4)

            nameCSV = str(response.get('ticket_code')) + ".tyto"
            with open(nameCSV, 'w') as f:
                f.write(response.get('ticket_code') + "\n")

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

            if virtualCode != False:
                handle_print_qris(virtualCode)

            # time.sleep(2)

            if total_price == 0:
                update_translog(response, None, None, None)
                finalize_transaction_and_open_gate(
                    "pembayaran tidak diperlukan", ip_address)
                return True
            else:
                logging.info("QR valid, harga > 0. Masuk ke loop pembayaran.")

                # main_widget.mode = "welcome"
                main_widget.set_welcome_text(
                    "PROSES PEMBAYARAN... JANGAN LEPASKAN KARTU"
                )
                main_widget.update()
                # time.sleep(0.5)

                return handle_payment_loop(ip_address)
        else:
            raise ValueError("Ticket tidak valid")
    except Exception as e:
        reset_ui_on_error(str(e), ip_address, "payment")
        return False


def handle_card_tap(serial_emoney, ip_address):
    try:
        # 1. Tap Pertama: Cek saldo untuk dapat nomor kartu
        success, card_data, serial_emoney = serial_handler.check_balance(
            serial_emoney)

        print(f"From check balance: {json.dumps(card_data)}")
        if not success:
            if card_data:
                return False
            raise ValueError("Gagal baca kartu emoney")

        card_number = card_data.get('card_number')
        if not card_number:
            return False  # Tidak dapat nomor kartu

        logging.info(
            f"Kartu terdeteksi ({card_number}). Validasi harga ke server...")

        text_validate = "validate to server: " + card_number
        main_widget.set_welcome_text(text_validate.upper())
        main_widget.update()

        # 2. Validasi ke server berdasarkan nomor kartu
        # CATATAN: Anda perlu membuat fungsi `validate_emoney` di `transaction.py`
        success, response = validate_emoney(card_number)
        print(f"validate emoney: {response}")

        if not success:
            raise ValueError(response)

        with open(config.ACTIVE_TRANSACTION_FILE, "r") as file:
            transaction_data = json.load(file)
            logging.info("Membaca kembali data transaksi dari file.")

        print(f"data transaction: {json.dumps(transaction_data)}")

        print(transaction_data.get("status_gate"))

        if transaction_data.get("status_gate") == "payed":
            nameCSV = str(transaction_data.get('ticket_code')) + ".tyto"
            with open(nameCSV, 'w') as f:
                f.write(transaction_data.get('ticket_code') + "\n")

            update_translog(transaction_data, None, None, None)

            finalize_transaction_and_open_gate("Selamat Jalan", ip_address)
            return True
        elif transaction_data.get("status_gate") == "generated":
            nameCSV = str(transaction_data.get('ticket_code')) + ".tyto"
            with open(nameCSV, 'w') as f:
                f.write(transaction_data.get('ticket_code') + "\n")

            # 3. Minta pengguna tap lagi untuk bayar
            main_widget.mode = "payment"

            total_price = int(transaction_data.get('total_price') or 0)
            payment_data = {
                "Ticket Code": transaction_data.get('ticket_code'),
                "Waktu Masuk": transaction_data.get('start_time'),
                "Total Waktu": f"{transaction_data.get('total_time')} Jam",
                "Total Harga": total_price,
                "Plat Nomor": transaction_data.get('plat')
            }

            main_widget.set_payment_data(payment_data)
            main_widget.set_vehicle_image(transaction_data.get("foto"))
            main_widget.set_welcome_text(
                "TRANSAKSI DITEMUKAN TAP LAGI UNTUK BAYAR")
            main_widget.update()

            time.sleep(1)

            if total_price == 0:
                update_translog(transaction_data, None, None, None)
                finalize_transaction_and_open_gate(
                    "pembayaran tidak diperlukan", ip_address)
                return True
            else:
                logging.info("QR valid, harga > 0. Masuk ke loop pembayaran.")

                main_widget.mode = "payment"
                main_widget.set_welcome_text(
                    "PROSES PEMBAYARAN... JANGAN LEPASKAN KARTU"
                )
                main_widget.update()
                time.sleep(0.5)

                return handle_payment_loop(ip_address)
        else:
            raise ValueError(response)
    except Exception as e:
        reset_ui_on_error(str(e), ip_address, "payment")
        return False


def lpr_loop():
    global serial_lpr, IP_Raspi, lpr_is_busy
    if not os.path.exists('/dev/ttyACM0'):
        print("LPR device not found. Skipping.")
        serial_lpr = None
        return False

    serial_lpr, _ = serial_handler.init_serial(
        '/dev/ttyACM0', 9600, 0.1, "LPR")

    while True:
        try:
            if lpr_is_busy:
                time.sleep(0.1)
                continue

            data, flagIn, serial_lpr = serial_handler.read_lpr(serial_lpr)

            if flagIn and data:
                lpr_is_busy = True
                print(f"[LPR] Data: {data}")

                success, message = handle_lpr(data, IP_Raspi)
                if success:
                    lpr_is_busy = False
                    print(f"[LPR] {message}")
                else:
                    lpr_is_busy = False
                    print(f"[LPR Error] {message}")
        except Exception as e:
            lpr_is_busy = False
            print(f"[LPR Error] {e}")
        time.sleep(0.1)


def handle_lpr(dataLpr, IP_Raspi):
    try:
        cleaned_string = dataLpr.encode('ascii', 'ignore').decode('ascii')
        # print(cleaned_string)

        with open("lpr.txt", "w") as f:
            f.write(cleaned_string + "\n")
        print(f"License Plate Detected: {dataLpr}")
        oled_handler.print_oled(IP_Raspi, "License Plate Detected", dataLpr)

        return True, "File lpr saved successfully"
    except Exception as e:
        print(f"Error saving LPR data: {e}")
        oled_handler.print_oled(IP_Raspi, "Error saving LPR data")
        return False, f"Error saving LPR data: {e}"


# --- FUNGSI BARU UNTUK RFID ---


def handle_rfid(dataRfid, ip_address):
    """
    Mengelola alur member RFID. Jika valid, langsung buka gerbang.
    """
    try:
        logging.info(f"RFID Member terdeteksi: {dataRfid}")

        # Asumsi `validate_rfid` akan mengembalikan (True, "Pesan Sukses") atau (False, "Pesan Error")
        success, message = validate_rfid(dataRfid)

        if success:
            # Jika member valid, tidak perlu pembayaran, langsung buka gerbang
            logging.info(f"Member RFID valid. Membuka gerbang.")
            finalize_member_exit("Selamat Jalan", ip_address)
            return True
        else:
            # Jika tidak valid, tampilkan pesan error
            raise ValueError(message or "Kartu RFID tidak valid")

    except Exception as e:
        reset_ui_on_error(str(e), ip_address, "payment")
        return False
# =================================================================
# BAGIAN 6: INTI PROGRAM (MAIN LOOP DENGAN STATE MACHINE)
# =================================================================


def run_main_loop():
    global main_widget, IP_Raspi
    IP_Raspi = get_raspberry_ip()
    serial_rfid, serial_qr, serial_emoney = init_serial_ports()
    setup_gpio([R1, R2])
    system_state = "IDLE"
    logging.info("Main loop dimulai. State awal: IDLE")

    while True:
        # print(system_state)

        loop1_state = GPIO.input(Loop1)

        if system_state == "IDLE":
            if loop1_state == GPIO.LOW:
                logging.info(
                    "Kendaraan terdeteksi. State: IDLE -> WAITING_INPUT")
                main_widget.mode = "welcome"
                main_widget.set_welcome_text(
                    "silahkan tempelkan kartu atau scan ticket".upper())
                main_widget.update()
                oled_handler.print_oled(IP_Raspi, "Kendaraan terdeteksi")
                sound_handler.play_vehicle_detected_sound(
                    "../assets/print_ticket.mp3")
                system_state = "WAITING_INPUT"

        elif system_state == "WAITING_INPUT":
            if loop1_state == GPIO.HIGH:
                logging.info("Kendaraan pergi. State: WAITING_INPUT -> IDLE")
                if os.path.exists(config.ACTIVE_TRANSACTION_FILE):
                    os.remove(config.ACTIVE_TRANSACTION_FILE)

                if os.path.exists("lpr.txt"):
                    os.remove("lpr.txt")

                main_widget.mode = "welcome"
                main_widget.set_welcome_text(
                    os.getenv("WELCOME_TEXT").upper())
                main_widget.update()
                oled_handler.print_oled("System Ready", IP_Raspi)
                system_state = "IDLE"
                continue

            # Prioritaskan pembacaan QR Code
            dataQR, flagIn, serial_qr = serial_handler.read_qr_code(serial_qr)
            if flagIn and dataQR:
                if handle_qr(dataQR, IP_Raspi):
                    system_state = "WAITING_EXIT"
                else:
                    system_state = "WAITING_INPUT"
                continue

            # (Tambahkan logika RFID di sini jika perlu)
            dataRfid, flagIn, serial_rfid = serial_handler.read_rfid(
                serial_rfid)
            if flagIn and dataRfid:
                if handle_rfid(dataRfid, IP_Raspi):
                    print(f"rfid number: {dataRfid}")
                    system_state = "WAITING_EXIT"
                else:
                    system_state = "WAITING_INPUT"
                continue

            # Jika tidak ada QR, coba alur tap e-money langsung
            if os.path.exists(config.ACTIVE_TRANSACTION_FILE):
                if handle_payment_loop(IP_Raspi):
                    system_state = "WAITING_EXIT"
            else:  # Jika tidak ada transaksi aktif, coba alur tap-in tap-out
                if handle_card_tap(serial_emoney, IP_Raspi):
                    system_state = "WAITING_EXIT"

        # --- PERBAIKAN 3: Logika menunggu HANYA ada di sini ---
        elif system_state == "WAITING_EXIT":
            logging.info(
                "Transaksi berhasil, memasuki state WAITING_EXIT. Menunggu cetak invoice atau kendaraan keluar.")

            # 1. Beri kesempatan pengguna untuk cetak invoice.
            wait_for_invoice_button(IP_Raspi)

            # 2. Setelah window invoice selesai, pastikan mobil benar-benar sudah pergi.
            while GPIO.input(Loop1) == GPIO.LOW:
                time.sleep(0.1)

            # 3. Sekarang mobil sudah pasti pergi. Lakukan pembersihan.
            logging.info("Kendaraan telah keluar. Kembali ke state IDLE.")
            if os.path.exists(config.ACTIVE_TRANSACTION_FILE):
                os.remove(config.ACTIVE_TRANSACTION_FILE)

            main_widget.mode = "welcome"
            main_widget.set_welcome_text(
                os.getenv("WELCOME_TEXT").upper())
            main_widget.update()
            oled_handler.print_oled("System Ready", IP_Raspi)

            serial_handler.send_cancel_command()
            ui.switch_to_welcome_mode()
            # 4. Kembali ke state awal.
            system_state = "IDLE"

        time.sleep(0.1)

# =================================================================
# BAGIAN 7: SETUP & EKSEKUSI PROGRAM
# =================================================================


def copy_env_from_usb():
    """
    Mencari USB yang sudah di-mount otomatis oleh OS di /media/pi,
    menyalin file .env dan semua file gambar (.png, .jpg, dll.)
    yang ada di dalamnya.
    """
    auto_mount_base_path = "/media/pi"
    project_dir = os.path.dirname(os.path.abspath(__file__))
    local_env_path = os.path.join(project_dir, ".env")
    # Tentukan path folder assets
    assets_dir = os.path.join(project_dir, "assets")

    logging.info("Mencari USB drive yang ter-mount di %s...",
                 auto_mount_base_path)

    # Cek apakah direktori /media/pi ada
    if not os.path.isdir(auto_mount_base_path):
        logging.warning(
            f"Direktori auto-mount '{auto_mount_base_path}' tidak ditemukan. Melewatkan penyalinan dari USB.")
        return

    try:
        # Cari semua drive yang ter-mount di bawah /media/pi
        mounted_drives = os.listdir(auto_mount_base_path)

        if not mounted_drives:
            logging.info(
                "Tidak ada USB drive yang terdeteksi di %s.", auto_mount_base_path)
            return

        env_found = False
        for drive_name in mounted_drives:
            # Path lengkap ke direktori USB yang sedang dicek
            usb_drive_path = os.path.join(auto_mount_base_path, drive_name)
            usb_env_path = os.path.join(usb_drive_path, ".env")

            logging.info(f"Mengecek path: {usb_env_path}")

            # Jika file .env ditemukan di drive ini
            if os.path.exists(usb_env_path):

                # ---- Mulai Proses Penyalinan ----

                # 1. Salin file .env (seperti sebelumnya)
                shutil.copy(usb_env_path, local_env_path)
                logging.info(
                    f"✅ File .env berhasil disalin dari {usb_env_path}")
                env_found = True

                # 2. Pastikan folder 'assets' ada, jika tidak maka buat folder tersebut
                os.makedirs(assets_dir, exist_ok=True)

                # 3. Cari dan salin semua file gambar dari direktori USB yang sama
                logging.info(f"Mencari file gambar di {usb_drive_path}...")
                image_extensions = ('.png', '.jpg', '.jpeg', '.bmp', '.gif')
                images_copied_count = 0

                for filename in os.listdir(usb_drive_path):
                    if filename.lower().endswith(image_extensions):
                        source_image_path = os.path.join(
                            usb_drive_path, filename)
                        destination_image_path = os.path.join(
                            assets_dir, filename)

                        shutil.copy(source_image_path, destination_image_path)
                        logging.info(
                            f"✅ Gambar '{filename}' berhasil disalin ke folder assets.")
                        images_copied_count += 1

                if images_copied_count == 0:
                    logging.info(
                        "Tidak ada file gambar yang ditemukan untuk disalin.")

                # Hentikan pencarian setelah drive yang benar ditemukan dan semua file disalin
                break

        if not env_found:
            logging.warning(
                "⚠️ USB terdeteksi, namun file .env tidak ditemukan di dalamnya.")

    except Exception as e:
        logging.error(f"❌ Terjadi error saat proses copy dari USB: {e}")


def handle_print_qris(virtualCode):
    p = None
    try:
        try:
            p = Usb(
                config.PRINTER_VENDOR,
                config.PRINTER_PRODUCT,
                timeout=5000,
                in_ep=config.PRINTER_IN_EP,
                out_ep=config.PRINTER_OUT_EP,
                profile="TM-T88III"
            )
            p.open()

        except Exception as e:
            print(
                f"Error initializing printer: {str(e)}")
            try:
                p = Usb(
                    0x0483, 0x5743, timeout=5000, profile="TM-T88III")
                p.open()
                print("Fallback printer initialized.")
            except Exception as e2:
                print(
                    f"Fallback printer failed: {str(e2)}")
                return False, "Printer initialization failed"

        print("=== Mulai print ===")

        time.sleep(0.2)

        p.set(align='center', bold=True,
              width=2, height=2)
        p.text("QRIS PEMBAYARAN PARKIR\n\n")

        p.set(align='center', bold=True,
              width=1, height=1)
        p.text(f"{config.LABEL_UP}\n\n")

        p.set(align='center', bold=False,
              width=1, height=1)
        # text = (
        #     f"{'ID':13}: {data.get('ticket_code', '')}\n"
        #     f"{'Pintu':13}: {data.get('device_name', '')}\n"
        #     f"{'Waktu Masuk':13}: {data.get('start_time', '')}\n"
        #     f"{'Plat Nomor':13}: {data.get('plat', '')}\n"
        #     f"{'Status':13}: {data.get('status', '')}\n"
        # )
        # p.text(text)

        p.set(align='center')
        p.qr(str(virtualCode), size=8)
        p.text("\n\n")

        time.sleep(0.5)

        p.set(align='center', bold=False)
        p.text(f"Silahkan lakukan pembayaran melalui QRIS.\n")
        p.text(f"Setelah berhasil\n Scan ulang tiket parkir anda.\n\n")

        p.text(f"{config.LABEL_DOWN}\n")
        p.text(f"{config.LABEL_CENTER}\n\n")

        print("=== SELESAI print, akan cut ===")

        time.sleep(0.2)
        p.cut()

        time.sleep(0.2)
        p.close()

        print("Success print ticket")
        return True, "Print success"
    except Exception as e:
        print(f"Error printing ticket: {e}")
        return False, str(e)


def clear_transaction_lpr():
    if os.path.exists(config.ACTIVE_TRANSACTION_FILE):
        os.remove(config.ACTIVE_TRANSACTION_FILE)

    if os.path.exists("lpr.txt"):
        os.remove("lpr.txt")


def main():
    global main_widget, IP_Raspi

    copy_env_from_usb()

    load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))
    IP_Raspi = get_raspberry_ip()
    logging.info(f"IP Raspberry Pi: {IP_Raspi}")

    oled_handler.setup_oled()
    config.load_config()
    gpio_handler.setup_gpio()
    sound_handler.setup_sound()
    serial_handler.initialize_device()
    serial_handler.send_cancel_command()

    clear_transaction_lpr()

    main_widget = ui.show_ui()
    main_thread = threading.Thread(target=run_main_loop, daemon=True)
    main_thread.start()

    # --- TAMBAHAN BARU ---
    # Jalankan loop LPR di thread terpisah
    # lpr_thread = threading.Thread(target=lpr_loop, daemon=True)
    # lpr_thread.start()

    ui.app.exec_()


if __name__ == "__main__":
    main()
