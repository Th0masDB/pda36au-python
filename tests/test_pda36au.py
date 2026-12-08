import queue
import struct
import threading
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from usb.core import USBTimeoutError

from pda36au import PDA36AU


class FakePDADevice:
    def __init__(self):
        self.commands = []
        self.buffer_length = 0
        self.started = threading.Event()
        self.data = queue.Queue()
        self.block_on_start = None
        self.response_timeouts = 0

    def is_kernel_driver_active(self, interface):
        return False

    def write(self, endpoint, payload, timeout):
        command = payload[0]
        self.commands.append(command)
        if command == PDA36AU.CMD_SET_ADC_BUFFER_LENGTH:
            self.buffer_length = int.from_bytes(payload[1:], "little")
        elif command == PDA36AU.CMD_START_ADC:
            if self.block_on_start is not None:
                self.data.put(self.block_on_start)
                self.block_on_start = None
            self.started.set()
        elif command == PDA36AU.CMD_ABORT:
            self.started.clear()
        return len(payload)

    def read(self, endpoint, size, timeout):
        if endpoint == PDA36AU.EP_DATA_IN:
            seconds = timeout / 1000
            if self.started.wait(seconds):
                try:
                    return self.data.get(timeout=seconds)
                except queue.Empty:
                    pass
            raise USBTimeoutError("No ADC data")

        if self.response_timeouts:
            self.response_timeouts -= 1
            raise USBTimeoutError("Delayed command response")

        responses = {
            PDA36AU.CMD_GET_ADC_BUFFER_LENGTH: struct.pack("<I", self.buffer_length),
            PDA36AU.CMD_GET_CONVERSION_X: struct.pack("<f", 1.0),
            PDA36AU.CMD_GET_UNITS_X: b"us",
            PDA36AU.CMD_GET_OFFSET_Y: struct.pack("<f", 2.0),
            PDA36AU.CMD_GET_CONVERSION_Y: struct.pack("<f", 0.5),
            PDA36AU.CMD_GET_UNITS_Y: b"V",
        }
        return responses.get(self.commands[-1], b"\x01")


class PDA36AURecoveryTests(unittest.TestCase):
    def setUp(self):
        self.device = FakePDADevice()
        resources = ExitStack()
        self.addCleanup(resources.close)
        resources.enter_context(patch("usb.core.find", return_value=self.device))
        resources.enter_context(patch("usb.util.claim_interface"))
        resources.enter_context(patch("usb.util.release_interface"))
        resources.enter_context(patch("usb.util.dispose_resources"))
        self.pda = resources.enter_context(PDA36AU(command_timeout_ms=10, data_timeout_ms=10))

    def test_resumes_after_stalls_at_20_and_100_measurements(self):
        buffer_length = 8
        self.pda.start_continuous(buffer_length)
        original_scale = self.pda.get_scale()
        original_reader = self.pda._stream_thread
        with self.assertLogs("pda36au", level="WARNING") as messages:
            for index in range(1, 121):
                raw = struct.pack("<H", index) * (2 * buffer_length)
                if index in (21, 101):
                    self.device.block_on_start = raw
                else:
                    self.device.data.put(raw)

                block = self.pda.read_block(timeout=0.15)
                self.assertEqual(block.raw, raw)
                self.assertEqual(block.y_unit, "V")

        self.assertEqual(len(messages.records), 2)
        self.assertEqual(self.device.commands.count(PDA36AU.CMD_START_ADC), 3)
        self.assertEqual(self.device.commands.count(PDA36AU.CMD_GET_CONVERSION_Y), 1)
        self.assertEqual(self.device.buffer_length, buffer_length)
        self.assertIs(self.pda.get_scale(), original_scale)
        self.assertFalse(original_reader.is_alive())

    def test_stops_retrying_after_one_restart(self):
        self.pda.start_continuous()

        with self.assertLogs("pda36au", level="WARNING"):
            with self.assertRaisesRegex(TimeoutError, "eenmaal opnieuw gestart"):
                self.pda.read_block(timeout=0.03)

        self.assertEqual(self.device.commands.count(PDA36AU.CMD_START_ADC), 2)
        self.pda.stop_continuous()
        self.assertFalse(self.pda._stream_workers_alive())

    def test_reads_delayed_response_without_sending_the_command_twice(self):
        self.device.response_timeouts = 1

        self.assertEqual(self.pda.start_adc(), b"\x01")
        self.assertEqual(self.device.commands, [PDA36AU.CMD_START_ADC])

    def test_failed_start_stops_the_reader_and_allows_a_new_start(self):
        with patch.object(self.pda, "get_adc_status", side_effect=USBTimeoutError("No status")):
            with self.assertRaises(USBTimeoutError):
                self.pda.start_continuous()

        self.assertFalse(self.device.started.is_set())
        self.assertFalse(self.pda._stream_workers_alive())
        self.pda.start_continuous()
        self.assertTrue(self.device.started.is_set())

    def test_nonblocking_and_opted_out_reads_keep_their_timeout(self):
        self.pda.start_continuous()

        with self.assertRaises(TimeoutError):
            self.pda.read_block(timeout=0)
        with self.assertRaises(TimeoutError):
            self.pda.read_block(timeout=0.01, recover_on_timeout=False)
        self.assertIsNone(self.pda.read_latest_block())
        self.assertEqual(self.device.commands.count(PDA36AU.CMD_START_ADC), 1)
