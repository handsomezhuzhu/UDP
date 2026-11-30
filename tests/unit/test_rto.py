import unittest

from rudp.rto import RttEstimator


class RttEstimatorTests(unittest.TestCase):
    def test_first_sample_sets_srtt_and_rto(self) -> None:
        estimator = RttEstimator(initial_rto=1.0, min_rto=0.1, max_rto=3.0)

        rto = estimator.sample(0.2)

        self.assertAlmostEqual(estimator.srtt or 0, 0.2)
        self.assertAlmostEqual(estimator.rttvar or 0, 0.1)
        self.assertAlmostEqual(rto, 0.6)
        self.assertEqual(estimator.samples, 1)

    def test_smoothing_and_clamping(self) -> None:
        estimator = RttEstimator(initial_rto=1.0, min_rto=0.2, max_rto=1.5)
        estimator.sample(1.0)

        rto = estimator.sample(10.0)

        self.assertLessEqual(rto, 1.5)
        self.assertEqual(estimator.samples, 2)

    def test_backoff_doubles_and_clamps(self) -> None:
        estimator = RttEstimator(initial_rto=0.2, min_rto=0.1, max_rto=0.5)

        self.assertAlmostEqual(estimator.backoff(), 0.4)
        self.assertAlmostEqual(estimator.backoff(), 0.5)
        self.assertAlmostEqual(estimator.backoff(), 0.5)

    def test_invalid_sample_is_rejected(self) -> None:
        estimator = RttEstimator()
        with self.assertRaises(ValueError):
            estimator.sample(-1)
        with self.assertRaises(ValueError):
            estimator.sample(float("nan"))


if __name__ == "__main__":
    unittest.main()
