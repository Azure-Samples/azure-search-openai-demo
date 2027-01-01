import logging
from abc import ABC, abstractmethod

import pandas as pd

logger = logging.getLogger("evaltools")


class BaseMetric(ABC):
    METRIC_NAME = "name_of_metric"
    PASSING_THRESHOLD = 4

    @classmethod
    @abstractmethod
    def get_aggregate_stats(cls, df):
        """Returns a dictionary of aggregate statistics for the metric"""
        pass

    @classmethod
    def get_aggregate_stats_for_numeric_rating(cls, df, rating_column_name):
        # Narrow down dataframe to just the metric
        df = df[[rating_column_name]]

        # Guard against empty input to avoid division by zero
        rows_before = len(df)
        if rows_before == 0:
            logger.warning("No ratings available for metric %s", rating_column_name)
            return {
                "pass_count": 0,
                "pass_rate": 0,
                "mean_rating": 0,
            }

        # Drop invalid ratings - strings like "Failed"
        df = df.apply(pd.to_numeric, errors="coerce")
        df = df.dropna()
        rows_after = len(df)
        if rows_before != rows_after:
            logger.warning(
                "Dropped %d invalid ratings for metric %s",
                rows_before - rows_after,
                rating_column_name,
            )

        # Count how many ratings met or exceeded the passing threshold
        pass_count = int(df[rating_column_name].apply(lambda rating: rating >= cls.PASSING_THRESHOLD).sum())

        return {
            "pass_count": pass_count,
            "pass_rate": round(pass_count / rows_before, 2),
            "mean_rating": round(df[rating_column_name].mean(), 2),
        }
