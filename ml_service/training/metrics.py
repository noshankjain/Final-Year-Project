"""
Survival & Diagnostic Metrics + Cox Proportional Hazards Loss + Breslow Calibration
=================================================================================
Pure PyTorch + NumPy implementations so evaluation never breaks if optional
survival packages (like lifelines) are not installed.
"""

import numpy as np
import torch


def cox_ph_loss(log_risks: torch.Tensor, times: torch.Tensor, events: torch.Tensor) -> torch.Tensor:
    """
    Negative log partial likelihood for right-censored survival data (Cox PH).

    Args:
        log_risks: Predicted log hazard ratios, shape (N,) or (N, 1).
        times:     Observed survival/censoring times (months > 0), shape (N,).
        events:    Event indicator (1.0 = deceased / event observed, 0.0 = living / censored), shape (N,).

    Returns:
        Scalar PyTorch loss tensor (averaged over observed events).
    """
    log_risks = log_risks.view(-1)
    times = times.view(-1)
    events = events.view(-1)

    # Need at least 2 samples and 1 uncensored event to form a risk set
    num_events = torch.sum(events)
    if log_risks.numel() < 2 or num_events < 1.0:
        return log_risks.sum() * 0.0

    # Clamp log risks for numerical stability in exp()
    log_risks = torch.clamp(log_risks, min=-10.0, max=10.0)

    # Sort descending by time so risk set at index i is simply indices 0..i
    order = torch.argsort(times, descending=True)
    sorted_risks = log_risks[order]
    sorted_events = events[order]

    # Log-cumsum-exp trick for numerical stability
    max_risk = torch.max(sorted_risks).detach()
    exp_risks = torch.exp(sorted_risks - max_risk)
    cumsum_exp = torch.cumsum(exp_risks, dim=0)
    log_risk_set = torch.log(cumsum_exp + 1e-8) + max_risk

    # Partial likelihood summed over observed events
    uncensored_ll = sorted_risks - log_risk_set
    nll = -torch.sum(uncensored_ll * sorted_events) / (num_events + 1e-8)
    return nll


def concordance_index(times, events, risks) -> float:
    """
    Exact Harrell's C-index (higher risk should correspond to shorter survival time).
    Pure NumPy implementation (handles ties identically to lifelines).
    """
    times = np.asarray(times, dtype=np.float64).ravel()
    events = np.asarray(events, dtype=np.float64).ravel()
    risks = np.asarray(risks, dtype=np.float64).ravel()

    concordant = 0.0
    permissible = 0.0
    n = len(times)
    for i in range(n):
        if events[i] != 1:
            continue
        for j in range(n):
            if i == j:
                continue
            if times[j] > times[i] or (times[j] == times[i] and events[j] == 0):
                permissible += 1.0
                if risks[i] > risks[j]:
                    concordant += 1.0
                elif risks[i] == risks[j]:
                    concordant += 0.5
    if permissible == 0.0:
        return 0.5
    return float(concordant / permissible)


def fit_breslow_s0(log_risks, times, events, horizon_months: float = 60.0) -> dict:
    """
    Fit Breslow baseline cumulative hazard H0(t) on the training set and return
    calibrated parameters to convert Cox log-risk predictions into 5-year survival
    probabilities S(60 | x) = S0(60) ** exp(log_risk - risk_center).
    """
    log_risks = np.asarray(log_risks, dtype=np.float64).ravel()
    times = np.asarray(times, dtype=np.float64).ravel()
    events = np.asarray(events, dtype=np.float64).ravel()

    if len(log_risks) == 0:
        return {"s0_60": 0.78, "risk_center": 0.0, "risk_std": 1.0}

    risk_center = float(np.mean(log_risks))
    risk_std = float(max(np.std(log_risks), 0.25))
    centered_exp = np.exp(np.clip(log_risks - risk_center, -8.0, 8.0))

    # Distinct event times <= horizon_months
    event_times = np.sort(np.unique(times[(events == 1) & (times <= horizon_months)]))
    h0 = 0.0
    for t in event_times:
        d_i = np.sum((times == t) & (events == 1))
        risk_set_sum = np.sum(centered_exp[times >= t])
        if risk_set_sum > 0:
            h0 += float(d_i / risk_set_sum)

    s0_60 = float(np.clip(np.exp(-h0), 0.05, 0.98))
    return {
        "s0_60": round(s0_60, 6),
        "risk_center": round(risk_center, 6),
        "risk_std": round(risk_std, 6),
    }


def predict_survival_and_risk(log_risk: float, breslow: dict) -> tuple[float, float]:
    """
    Convert raw Cox log-risk into calibrated (prognosis_risk_score, five_year_survival_prob).
    Both are in [0.01, 0.99] and monotonically opposite:
      - Higher prognosis_risk_score => Higher mortality risk
      - Higher five_year_survival_prob => Higher probability of surviving >= 5 years
    """
    s0_60 = float(breslow.get("s0_60", 0.78))
    risk_center = float(breslow.get("risk_center", 0.0))
    risk_std = float(max(breslow.get("risk_std", 1.0), 0.25))

    centered = float(np.clip(log_risk - risk_center, -6.0, 6.0))
    surv_prob = float(np.clip(s0_60 ** np.exp(centered), 0.01, 0.99))

    # Normalized sigmoid risk score centered around 0.5 at population average risk
    z_risk = centered / risk_std
    risk_score = float(np.clip(1.0 / (1.0 + np.exp(-z_risk)), 0.01, 0.99))
    return risk_score, surv_prob
