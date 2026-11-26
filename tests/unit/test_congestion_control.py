import unittest

from rudp.congestion_control import (
    CongestionAlgorithm,
    CongestionController,
    CongestionState,
)


class CongestionControllerTests(unittest.TestCase):
    def test_slow_start_grows_until_threshold(self) -> None:
        controller = CongestionController(mss=100, initial_cwnd_packets=1, initial_ssthresh_packets=3)

        controller.on_new_ack(100)
        controller.on_new_ack(100)

        self.assertEqual(controller.cwnd, 300)
        self.assertEqual(controller.state, CongestionState.CONGESTION_AVOIDANCE)

    def test_timeout_reduces_window(self) -> None:
        controller = CongestionController(mss=100, initial_cwnd_packets=8)
        old_cwnd = controller.cwnd

        controller.on_timeout()

        self.assertEqual(controller.cwnd, 100)
        self.assertEqual(controller.ssthresh, old_cwnd // 2)

    def test_tahoe_and_reno_handle_fast_retransmit_differently(self) -> None:
        tahoe = CongestionController(mss=100, algorithm=CongestionAlgorithm.TAHOE)
        reno = CongestionController(mss=100, algorithm=CongestionAlgorithm.RENO)
        tahoe.cwnd = reno.cwnd = 800

        tahoe.on_fast_retransmit()
        reno.on_fast_retransmit()

        self.assertEqual(tahoe.cwnd, 100)
        self.assertEqual(reno.state, CongestionState.FAST_RECOVERY)
        self.assertGreater(reno.cwnd, tahoe.cwnd)

    def test_send_budget_uses_both_windows(self) -> None:
        controller = CongestionController(mss=100, initial_cwnd_packets=4)

        self.assertEqual(controller.send_budget(peer_rwnd=250, bytes_in_flight=50), 200)


if __name__ == "__main__":
    unittest.main()
