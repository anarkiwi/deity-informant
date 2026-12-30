//! Whole-program lifting, discovery and replay for Python.

mod discovery;
mod records;
mod wholeprog;

use pyo3::prelude::*;

/// ``[(phase, seconds, runs)]`` of the native lift's phases since the last call.
#[pyfunction]
fn phase_times() -> Vec<(&'static str, f64, u32)> {
    di_lift::prof::take()
}

/// ``[(lo, hi)]`` of the byte pairs the instructions at ``starts`` in the full memory ``image`` read
/// as one address, but those of page 1 (``di_lift::analysis::pointer_pairs``).
#[pyfunction]
fn pointer_pairs(image: &[u8], starts: Vec<u16>) -> PyResult<Vec<(u16, u16)>> {
    let img: &[u8; 0x10000] = image
        .try_into()
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("image must be 64 KiB"))?;
    Ok(di_lift::analysis::pointer_pairs(img, starts.into_iter()))
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(phase_times, m)?)?;
    m.add_function(wrap_pyfunction!(pointer_pairs, m)?)?;
    m.add_class::<wholeprog::Program>()?;
    m.add_class::<wholeprog::Session>()?;
    m.add_class::<wholeprog::LiftSession>()?;
    m.add_function(wrap_pyfunction!(wholeprog::lift_program, m)?)?;
    m.add_function(wrap_pyfunction!(wholeprog::lift_many, m)?)?;
    m.add_function(wrap_pyfunction!(wholeprog::reference_call, m)?)?;
    m.add_function(wrap_pyfunction!(wholeprog::reference_calls, m)?)?;
    m.add("NREG", di_lift::ir::NREG)?;
    Ok(())
}
