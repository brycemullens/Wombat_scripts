# -*- coding: utf-8 -*-
"""Experimental efficiency-map-guided FFT filter for WOMBAT.

Native CPython/NumPy backend for later integration into Gumtree through JEP.
Calibrate once from the SAME efficiency map used during standard reduction.
The reciprocal map supplies frequency only; no amplitude or phase is
transferred to the sample and no second efficiency correction is applied.
Only zero-based channels 20..850 of unstepped 968-channel data may change.
The caller must independently confirm physical channel order, matching
efficiency calibration, no straightening, no additional gain correction,
and no intensity rescaling before using the current intensity threshold.

The fitted filter uncertainty and induced covariance are not propagated.
The existing blocked within-pattern validation is not independent proof
of Bragg peak integrity. Keep the original pattern for comparison.

Public API: calibrate_efficiency(efficiency), analyse(y, frequency),
filter_pattern(y, frequency, apply=True).
NumPy is the only required numerical dependency. No Gumtree imports.
"""
import numpy as np

FIRST, LAST, EXPECTED_N = 20, 850, 968
EXPECTED_MAP_SHAPE = (128, 968)
ROW_FIRST, ROW_LAST = 20, 106
MIN_VALID_ROW_FRACTION = 0.80
MIN_ROW_AGREEMENT = 0.80
MIN_PEAK_PROMINENCE = 3.0
MIN_MAP_AMPLITUDE_PERCENT = 0.1  # provisional calibration guard
DRIFT_GRID = np.linspace(-.012, .012, 121)
CV_SEEDS = (12, 23, 47, 99, 123)

def _median_filter_nearest(a, size=41):
    half = size // 2
    padded = np.pad(np.asarray(a, dtype=float), (half,half), mode='edge')
    # NumPy median of 41 bins; output identical in intent to scipy median_filter.
    return np.asarray([np.median(padded[i:i+size]) for i in range(len(a))])


def _gauss_nearest(a, sigma=4., truncate=4.):
    radius = int(truncate * sigma + .5)
    x = np.arange(-radius, radius+1)
    kernel = np.exp(-.5 * (x / sigma)**2)
    kernel /= kernel.sum()
    padded = np.pad(np.asarray(a, dtype=float), (radius,radius), mode='edge')
    return np.convolve(padded, kernel, mode='valid')


def baseline(a):
    return _gauss_nearest(_median_filter_nearest(a, 41), 4.)


def _dilate(mask, n):
    mask = np.asarray(mask, dtype=bool).copy()
    for _ in range(n):
        mask = mask | np.r_[False, mask[:-1]] | np.r_[mask[1:], False]
    return mask


def _rms(a):
    a = np.asarray(a)
    return float(np.sqrt(np.mean(a*a))) if a.size else float('nan')


def calibrate_efficiency(efficiency):
    """Return a validated four-channel frequency and diagnostic statistics.

    The map is a 128 x 968 multiplicative efficiency correction. Its
    reciprocal approximates detector response. Each fully valid row is
    detrended before robust pooling, using the original 41-channel median
    and sigma=4 Gaussian baseline. No sample correction is performed here.
    """
    eff = np.asarray(efficiency, dtype=float)
    if eff.shape != EXPECTED_MAP_SHAPE:
        raise ValueError('Expected efficiency map shape (128, 968)')
    region = eff[ROW_FIRST:ROW_LAST+1, FIRST:LAST+1]
    # Reject invalid rows instead of inventing missing detector responses.
    good_rows = np.all(np.isfinite(region) & (region > 0), axis=1)
    n_total = region.shape[0]
    n_valid = int(good_rows.sum())
    if n_valid < int(np.ceil(MIN_VALID_ROW_FRACTION*n_total)):
        raise ValueError('Insufficient valid efficiency-map rows: %d/%d' %
                         (n_valid, n_total))

    raw = 1.0 / region[good_rows]
    if not np.all(np.isfinite(raw)):
        raise ValueError('Nonfinite reciprocal detector response')
    residuals = []
    for row in raw:
        b = baseline(row)
        if np.any(b <= 0) or not np.all(np.isfinite(b)):
            raise ValueError('Invalid efficiency baseline')
        residuals.append(row / b - 1.0)
    residuals = np.asarray(residuals)
    master = np.median(residuals, axis=0)
    n = master.size
    freq = np.fft.rfftfreq(n)
    w = np.hanning(n)

    def spectrum(r):
        return 2.0 * np.abs(np.fft.rfft((r - r.mean()) * w)) / w.sum()

    amp = spectrum(master)
    band = (freq > .22) & (freq < .28)
    indices = np.flatnonzero(band)
    peak = int(indices[np.argmax(amp[band])])
    f0 = float(freq[peak])
    if abs(f0 - .25) > .012:
        raise ValueError('Efficiency map lacks a credible four-channel frequency')
    # Exclude the peak and neighbouring leakage bins when estimating floor.
    side = band & (np.abs(freq - f0) > 3.0/n)
    floor = float(np.median(amp[side]))
    peak_amp = float(amp[peak])
    if not np.isfinite(peak_amp) or 100.0*peak_amp < MIN_MAP_AMPLITUDE_PERCENT:
        raise ValueError('Four-channel map Fourier amplitude below %.2f%%' % MIN_MAP_AMPLITUDE_PERCENT)
    prominence = peak_amp / max(floor, 1e-12)
    if prominence < MIN_PEAK_PROMINENCE:
        raise ValueError('Four-channel peak insufficiently distinct: %.2fx' % prominence)

    row_peaks = np.array([indices[np.argmax(spectrum(r)[band])] for r in residuals])
    agree = int(np.sum(np.abs(row_peaks - peak) <= 1))
    if agree < int(np.ceil(MIN_ROW_AGREEMENT*n_valid)):
        raise ValueError('Four-channel frequency inconsistent across detector rows: %d/%d' %
                         (agree, n_valid))
    return dict(frequency=f0, frequency_bin_width=1.0/n,
                amplitude_percent=100.0*peak_amp, prominence=prominence,
                valid_rows=n_valid, consistent_rows=agree, total_rows=n_total)


def make_mask(y, minimum_counts=200.):
    j = np.arange(FIRST,LAST+1)
    b = baseline(y[j])
    r = (y[j] - b)/np.maximum(b,1.)
    good = (y[j]>minimum_counts) & np.isfinite(r)
    good &= ~_dilate(r > .065,7)
    good &= ~_dilate(r < -.10,3)
    good[:8] = False
    good[-8:] = False
    return j,b,r,good


def drift_fit(j,r,train,f0):
    """Original sample carrier plus linear phase drift; no calibration phase transfer."""
    base = 2*np.pi*f0*j
    centre = (FIRST + LAST)/2.
    best_loss = float('inf')
    best_wave = None
    best_delta = None
    best_amp = None
    for delta in DRIFT_GRID:
        phase = base + delta*(j-centre)
        X = np.column_stack((np.ones(len(j)),np.cos(phase),-np.sin(phase)))
        co = np.linalg.lstsq(X[train],r[train],rcond=None)[0]
        loss = np.mean((r[train]-np.dot(X[train],co))**2)
        if loss < best_loss:
            best_loss = loss
            best_wave = np.dot(X[:,1:],co[1:])
            best_delta = float(delta)
            best_amp = float(np.hypot(co[1],co[2]))
    return best_wave,best_delta,best_amp


def evaluate(j,r,good,f0):
    labels = (j-FIRST)//8
    scores = []
    for seed in CV_SEEDS:
        rng = np.random.default_rng(seed)
        unique_labels = np.unique(labels)
        selection = rng.choice(unique_labels,size=int(np.ceil(len(unique_labels)*.25)),replace=False)
        test = good & np.isin(labels, selection)
        train = good & ~test
        if train.sum()<80 or test.sum()<25:
            raise ValueError('Insufficient held-out baseline points for valid CV')
        pred,_,_ = drift_fit(j,r,train,f0)
        denominator = _rms(r[test])
        if not np.isfinite(denominator) or denominator <= 1e-12:
            raise ValueError('No measurable held-out baseline variation')
        score = 100.*(1.-_rms((r-pred)[test])/denominator)
        scores.append(float(score))
    return scores


def analyse(intensities, frequency, minimum_counts=200., min_cv_percent=3.0,
            min_positive_folds=4, max_amplitude_percent=6.0, min_baseline_bins=100):
    y = np.asarray(intensities, dtype=float)
    if y.shape != (EXPECTED_N,):
        raise ValueError('Need exactly 968 detector channels (no axis rebinned/cropped)')
    if not np.all(np.isfinite(y)):
        raise ValueError('Nonfinite sample counts')
    frequency = float(frequency)
    if not np.isfinite(frequency) or abs(frequency - .25) > .012:
        raise ValueError('Invalid four-channel reference frequency')
    if not np.isfinite(minimum_counts) or minimum_counts < 0:
        raise ValueError('Invalid minimum intensity threshold')
    j,b,r,good = make_mask(y,minimum_counts)
    if good.sum()<min_baseline_bins:
        raise ValueError('Not enough peak-free baseline points: %d' % int(good.sum()))
    pred,delta,amp = drift_fit(j,r,good,frequency)
    scores = evaluate(j,r,good,frequency)
    average = float(np.mean(scores))
    positives = int(sum(s>0 for s in scores))
    permitted = bool(average>=min_cv_percent and positives>=min_positive_folds and
                     amp*100<=max_amplitude_percent)
    # Keep the 24-channel fade in the prior reference implementation.
    fade = np.ones(len(j))
    edge = np.sin(np.linspace(0.,np.pi/2.,24))**2
    fade[:24] = edge
    fade[-24:] = edge[::-1]
    corrected = y.copy()
    if permitted:
        corrected[j] -= b * fade * pred
        if not np.all(np.isfinite(corrected)):
            raise ValueError('Nonfinite corrected intensities; refusing to apply')
    return dict(original=y, corrected=corrected, channels=j, background=b,
                residual=r, mask=good, ripple=pred, fade=fade,
                frequency=frequency, delta=delta, amplitude_percent=amp*100,
                effective_frequency=frequency+delta/(2*np.pi),
                n_good=int(good.sum()),
                cv_scores=scores, cv_mean=average, n_positive=positives,
                accepted=permitted,
                in_sample_before=100*_rms(r[good]),
                in_sample_after=100*_rms((r-fade*pred)[good]))


def filter_pattern(y, frequency, apply=True):
    """Return (intensities, message, result). Fail closed; never mutate y.

    Only invoke the backend for validated unstepped, unrescaled 1D patterns.
    result is None if disabled or skipped, and a diagnostics dictionary for
    an evaluated pattern. Uncertainties are NOT modified in this backend.
    """
    original = np.asarray(y, dtype=float).copy()
    if not apply:
        return original, 'FFT filter disabled; original unchanged', None
    try:
        result = analyse(original, frequency)
        accepted = result['accepted']
        message = ('FFT filter: %s | reference %.8f cycles/channel | '
                   'held-out RMS improvement %.2f%% | fitted amplitude %.3f%% | '
                   'filter uncertainty not propagated') % (
                       'PASS' if accepted else 'REJECT (unchanged)',
                       result['frequency'], result['cv_mean'], result['amplitude_percent'])
        return result['corrected'] if accepted else original, message, result
    except Exception as exc:
        return original, 'FFT filter SKIPPED / ORIGINAL UNCHANGED: %s' % str(exc), None


def _jep():
    """Optional bridge for a later Jython frontend using shared CSV strings.

    The frontend must call 'calibrate' once per reduction run and keep the
    returned frequency only if success is True. 'filter' then operates on
    each valid sample. Calling this script does not require h5py.
    """
    global wom_fft_success, wom_fft_report, wom_fft_reference
    global wom_fft_result_csv, wom_fft_accepted
    wom_fft_success = False
    wom_fft_accepted = False
    wom_fft_reference = float('nan')
    wom_fft_result_csv = ''
    wom_fft_report = 'FFT filter did not execute; original data unchanged'
    try:
        task = str(wom_fft_task)
        if task == 'calibrate':
            flat = np.fromstring(str(wom_fft_eff_csv), sep=',', dtype=float)
            if flat.size != EXPECTED_MAP_SHAPE[0]*EXPECTED_MAP_SHAPE[1]:
                raise ValueError('Incomplete efficiency-map transfer')
            result = calibrate_efficiency(flat.reshape(EXPECTED_MAP_SHAPE))
            wom_fft_reference = result['frequency']
            wom_fft_report = ('FFT calibration: %.8f cycles/channel | peak %.2fx local median | '
                              'consistent rows %d/%d' %
                              (result['frequency'], result['prominence'],
                               result['consistent_rows'], result['valid_rows']))
            wom_fft_success = True
        elif task == 'filter':
            y = np.fromstring(str(wom_fft_signal_csv), sep=',', dtype=float)
            wom_fft_result_csv = ','.join('%.17g' % v for v in y)
            new, message, result = filter_pattern(y, float(wom_fft_input_frequency))
            wom_fft_result_csv = ','.join('%.17g' % v for v in new)
            wom_fft_report = message
            wom_fft_success = result is not None
            wom_fft_accepted = bool(result is not None and result['accepted'])
        else:
            raise ValueError('Unknown FFT bridge task: %s' % task)
    except Exception as exc:
        wom_fft_report = 'FFT filter SKIPPED / ORIGINAL UNCHANGED: %s' % str(exc)


# JEP runScript executes into a shared namespace with this flag set;
# ordinary Python imports only expose the API and never run the bridge.
if 'wom_fft_task' in globals():
    _jep()
