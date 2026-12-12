import React, { useCallback, useState } from 'react';
import { useDropzone } from 'react-dropzone';
import {
  UploadCloud, FileImage, X, AlertCircle, AlertTriangle,
  ArrowRight, Microscope, Activity
} from 'lucide-react';

// Sample uploaded image using canvas to auto-detect H&E Histopathology vs Breast Ultrasound
const inspectImageModality = (file) => {
  return new Promise((resolve) => {
    const img = new Image();
    const url = URL.createObjectURL(file);

    img.onload = () => {
      try {
        const SAMPLE = 50;
        const canvas = document.createElement('canvas');
        canvas.width = SAMPLE;
        canvas.height = SAMPLE;
        const ctx = canvas.getContext('2d');
        ctx.drawImage(img, 0, 0, SAMPLE, SAMPLE);
        const { data } = ctx.getImageData(0, 0, SAMPLE, SAMPLE);
        URL.revokeObjectURL(url);

        let totalSpread = 0;
        let grayPixels = 0;
        let pinkPurplePixels = 0;
        let nonWhiteCount = 0;
        const TOTAL = SAMPLE * SAMPLE;

        for (let i = 0; i < data.length; i += 4) {
          const r = data[i], g = data[i + 1], b = data[i + 2];
          if (r > 235 && g > 235 && b > 235) continue;
          nonWhiteCount++;

          const max = Math.max(r, g, b);
          const min = Math.min(r, g, b);
          const spread = max - min;
          totalSpread += spread;

          if (spread < 5) grayPixels++;

          const sat = max > 0 ? spread / max : 0;
          const isPink = r > 150 && g > 70 && g < 215 && b > 80 && b < 215 && spread > 8;
          const isPurple = r > 70 && r < 210 && g < 160 && b > 90 && sat > 0.08;
          if (isPink || isPurple) pinkPurplePixels++;
        }

        const denom = Math.max(nonWhiteCount, 1);
        const avgSpread = totalSpread / denom;
        const grayRatio = grayPixels / denom;
        const pinkPurpleRatio = pinkPurplePixels / TOTAL;

        // True grayscale scan (R≈G≈B) -> Breast Ultrasound domain
        if (avgSpread < 3.5 || grayRatio > 0.85) {
          resolve({ valid: true, detectedModality: 'ultrasound' });
          return;
        }

        // Characteristic pink/purple or pale-stained H&E tissue signature
        if (pinkPurpleRatio >= 0.04 || avgSpread >= 5.5) {
          resolve({ valid: true, detectedModality: 'histopathology' });
          return;
        }

        // Unusual color tint that doesn't match ultrasound or H&E stain cleanly
        resolve({
          valid: false,
          detectedModality: 'histopathology',
          message: 'This color profile does not match typical H&E pink/purple tissue staining or grayscale breast ultrasound. Results may be less reliable unless confirmed.',
        });
      } catch {
        URL.revokeObjectURL(url);
        resolve({ valid: true, detectedModality: 'histopathology' });
      }
    };

    img.onerror = () => {
      URL.revokeObjectURL(url);
      resolve({ valid: true, detectedModality: 'histopathology' });
    };

    img.src = url;
  });
};

const WSIDropzone = ({ onFileSelect, file, imageModality = 'auto', onModalityChange }) => {
  const [error, setError] = useState(null);
  const [validationWarning, setValidationWarning] = useState(null);
  const [pendingFile, setPendingFile] = useState(null);
  const [validating, setValidating] = useState(false);

  const processFile = useCallback(async (accepted) => {
    if (!accepted?.length) return;
    const f = accepted[0];
    setValidating(true);
    setValidationWarning(null);
    setError(null);

    const result = await inspectImageModality(f);
    setValidating(false);

    if (onModalityChange && result.detectedModality) {
      onModalityChange(result.detectedModality);
    }

    if (!result.valid) {
      setPendingFile(f);
      setValidationWarning({ message: result.message });
    } else {
      onFileSelect(f);
    }
  }, [onFileSelect, onModalityChange]);

  const onDrop = useCallback((acceptedFiles, rejectedFiles) => {
    if (rejectedFiles?.length > 0) {
      setError('Please upload a valid image file (TIFF, SVS, PNG, JPG).');
      setValidationWarning(null);
      setPendingFile(null);
      return;
    }
    processFile(acceptedFiles);
  }, [processFile]);

  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    onDrop,
    accept: { 'image/*': ['.png', '.jpg', '.jpeg', '.tiff', '.tif'] },
    maxFiles: 1,
  });

  const removeFile = (e) => {
    e.stopPropagation();
    onFileSelect(null);
    setError(null);
    setValidationWarning(null);
    setPendingFile(null);
    if (onModalityChange) onModalityChange('auto');
  };

  const proceedAnyway = () => {
    if (pendingFile) {
      onFileSelect(pendingFile);
      setPendingFile(null);
      setValidationWarning(null);
    }
  };

  const dismissWarning = () => {
    setPendingFile(null);
    setValidationWarning(null);
  };

  const activeModality = imageModality === 'ultrasound' ? 'ultrasound' : 'histopathology';

  return (
    <div className="w-full space-y-3">
      {/* Unrecognized color profile warning (soft override allowed) */}
      {validationWarning && !file && (
        <div className="p-4 rounded-xl" style={{ background: 'rgba(150,106,40,0.08)', border: '1px solid rgba(150,106,40,0.28)' }}>
          <div className="flex items-start gap-3">
            <AlertTriangle className="w-5 h-5 flex-shrink-0 mt-0.5" style={{ color: 'var(--role-warning)' }} />
            <div className="flex-1">
              <p className="text-sm font-semibold mb-1" style={{ color: 'var(--role-warning)' }}>
                Unusual image color profile detected
              </p>
              <p className="text-xs leading-relaxed mb-3" style={{ color: 'var(--text-secondary)' }}>
                {validationWarning.message}
              </p>
              <div className="flex gap-2 flex-wrap">
                <button
                  onClick={dismissWarning}
                  className="btn-primary flex items-center gap-1.5"
                  style={{ padding: '7px 14px', fontSize: '13px' }}
                >
                  Choose another image
                </button>
                <button
                  onClick={proceedAnyway}
                  className="btn-secondary flex items-center gap-1.5"
                  style={{ padding: '7px 14px', fontSize: '13px' }}
                >
                  Upload anyway <ArrowRight size={13} />
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {!file ? (
        <div
          {...getRootProps()}
          className="border-2 border-dashed rounded-2xl p-10 flex flex-col items-center justify-center cursor-pointer transition-all duration-300"
          style={{
            borderColor: isDragActive ? 'var(--accent)' : error ? 'var(--role-malignant)' : 'var(--surface-border-hi)',
            background: isDragActive ? 'var(--accent-dim)' : error ? 'rgba(192,48,64,0.05)' : 'var(--surface-base)',
            transform: isDragActive ? 'scale(1.02)' : 'none',
            opacity: validating ? 0.7 : 1,
            pointerEvents: validating ? 'none' : 'auto',
          }}
        >
          <input {...getInputProps()} />
          <div
            className="w-16 h-16 rounded-full flex items-center justify-center mb-4 transition-colors"
            style={{
              background: isDragActive ? 'var(--accent)' : 'var(--surface-overlay)',
              color: isDragActive ? '#F1ECE6' : 'var(--accent)',
            }}
          >
            {validating
              ? <div className="w-7 h-7 border-2 rounded-full animate-spin" style={{ borderColor: 'var(--accent)', borderTopColor: 'transparent' }} />
              : <UploadCloud size={32} />
            }
          </div>

          <h3 className="text-lg font-semibold mb-1" style={{ color: 'var(--text-primary)' }}>
            {validating ? 'Inspecting imaging domain...' : isDragActive ? 'Drop scan here...' : 'Drag & drop diagnostic scan'}
          </h3>
          <p className="text-sm text-center max-w-md mb-1" style={{ color: 'var(--text-secondary)' }}>
            {validating
              ? 'Detecting H&E histopathology vs Breast Ultrasound...'
              : 'Supported: H&E Histopathology slides and Breast Ultrasound scans (PNG, JPG, TIFF). Max 500 MB.'}
          </p>
          {!validating && (
            <p className="text-xs text-center" style={{ color: 'var(--text-tertiary)' }}>
              Up to 5 representative regions are analyzed automatically via Attention MIL pooling.
            </p>
          )}

          {error && (
            <div className="mt-4 flex items-center gap-2 px-4 py-2 rounded-lg" style={{ background: 'rgba(192,48,64,0.08)', color: 'var(--role-malignant)' }}>
              <AlertCircle size={16} />
              <span className="text-sm">{error}</span>
            </div>
          )}
        </div>
      ) : (
        <div className="space-y-3">
          <div className="surface p-5 rounded-2xl flex items-center justify-between">
            <div className="flex items-center gap-4">
              <div className="w-12 h-12 rounded-xl flex items-center justify-center" style={{ background: 'var(--accent-dim)', color: 'var(--accent)' }}>
                <FileImage size={24} />
              </div>
              <div>
                <p className="font-medium" style={{ color: 'var(--text-primary)' }}>{file.name}</p>
                <p className="text-xs" style={{ color: 'var(--text-secondary)' }}>{(file.size / (1024 * 1024)).toFixed(2)} MB</p>
              </div>
            </div>
            <button
              onClick={removeFile}
              className="p-2 rounded-lg transition-colors"
              style={{ color: 'var(--text-tertiary)' }}
              onMouseEnter={e => { e.currentTarget.style.color = 'var(--role-malignant)'; e.currentTarget.style.background = 'rgba(192,48,64,0.08)'; }}
              onMouseLeave={e => { e.currentTarget.style.color = 'var(--text-tertiary)'; e.currentTarget.style.background = 'transparent'; }}
              aria-label="Remove file"
            >
              <X size={20} />
            </button>
          </div>

          {/* Explicit Domain Verification Toggle */}
          {onModalityChange && (
            <div
              className="p-3.5 rounded-xl flex flex-wrap items-center justify-between gap-3"
              style={{ background: 'var(--surface-base)', border: '1px solid var(--surface-border)' }}
            >
              <div>
                <p className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                  Imaging Domain Encoder
                </p>
                <p className="text-[11px]" style={{ color: 'var(--text-secondary)' }}>
                  Auto-detected from image profile. Override if needed.
                </p>
              </div>
              <div className="flex gap-2">
                {[
                  { id: 'histopathology', label: 'H&E Histopathology', icon: Microscope },
                  { id: 'ultrasound', label: 'Breast Ultrasound', icon: Activity },
                ].map(({ id, label, icon: ModIcon }) => {
                  const selected = activeModality === id;
                  return (
                    <button
                      type="button"
                      key={id}
                      onClick={() => onModalityChange(id)}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-all"
                      style={{
                        background: selected ? 'var(--accent)' : 'var(--surface-raised)',
                        color: selected ? '#F1ECE6' : 'var(--text-secondary)',
                        border: `1px solid ${selected ? 'var(--accent)' : 'var(--surface-border-hi)'}`,
                      }}
                    >
                      <ModIcon size={13} />
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
};

export default WSIDropzone;
