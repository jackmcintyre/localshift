"""Sensor modules for LocalShift integration."""

from .base import LocalShiftSensorBase
from .bookings import BookingsSensor
from .build import BuildSensor
from .cloud_event import CloudEventSensor
from .demand import DemandPeakSensor
from .forecast import (
    DecisionLogSensor,
    ForecastDiagnosticsSensor,
    ForecastHistorySensor,
    ForecastPricesSensor,
    MinimumTargetSOCSensor,
    NetElectricityCostSensor,
    OptimizerPlanGridSensor,
    OptimizerPlanSensor,
    SolarBatteryForecastSensor,
)
from .load_deviation import LoadDeviationSensor
from .misc import (
    ExcessSolarSensor,
    LoadShiftSignalSensor,
)
from .optimizer import (
    OptimizerPlanDetailedSensor,
    OptimizerSummarySensor,
    SolarForecastAccuracySensor,
)
from .pricing import (
    CheapChargeStopPriceSensor,
    ComparisonResultSensor,
    EffectiveCheapPriceSensor,
    PriceDeltaSensor,
    SolarWeightedAvgFITSensor,
)
from .solcast import (
    ForecastAccuracyComparisonSensor,
    SolcastConfidenceTodaySensor,
    SolcastConfidenceTomorrowSensor,
)
from .status import (
    AutomationReadySensor,
    DecisionLagSensor,
    EntityHealthSensor,
    ForecastAccuracySensor,
    ForecastStatusSensor,
    IntegrationStatusSensor,
    LearningDecisionHistorySensor,
)

__all__ = [
    # Base
    "LocalShiftSensorBase",
    "BookingsSensor",
    "BuildSensor",
    "CloudEventSensor",
    "DemandPeakSensor",
    # Pricing
    "EffectiveCheapPriceSensor",
    "CheapChargeStopPriceSensor",
    "SolarWeightedAvgFITSensor",
    "ComparisonResultSensor",
    "PriceDeltaSensor",
    # Forecast
    "SolarBatteryForecastSensor",
    "NetElectricityCostSensor",
    "DecisionLogSensor",
    "ForecastHistorySensor",
    "OptimizerPlanSensor",
    "ForecastPricesSensor",
    "OptimizerPlanGridSensor",
    "LoadDeviationSensor",
    "ForecastDiagnosticsSensor",
    "MinimumTargetSOCSensor",
    # Optimizer
    "OptimizerPlanDetailedSensor",
    "OptimizerSummarySensor",
    "SolarForecastAccuracySensor",
    # Learning
    "LearningDecisionHistorySensor",
    # Status
    "IntegrationStatusSensor",
    "EntityHealthSensor",
    "ForecastAccuracySensor",
    "ForecastStatusSensor",
    "AutomationReadySensor",
    "DecisionLagSensor",
    # Misc
    "ExcessSolarSensor",
    "LoadShiftSignalSensor",
    # Solcast (Issue #778)
    "SolcastConfidenceTodaySensor",
    "SolcastConfidenceTomorrowSensor",
    "ForecastAccuracyComparisonSensor",
]
