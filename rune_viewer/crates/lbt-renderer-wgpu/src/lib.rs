//! wgpu 3D building renderer, embedded Rune compositor pipeline, ray picking, and offscreen PNG pipeline.

pub mod camera;
pub mod core;
pub mod embedded;
pub mod error;
pub mod palette;
pub mod raypick;
#[cfg(not(target_arch = "wasm32"))]
pub mod renderer;

pub use camera::OrbitCamera;
pub use core::{PickHit, RenderState};
pub use embedded::EmbeddedSceneRenderer;
pub use error::RendererError;
pub use palette::{color_for_object, color_for_object_in_scene, resolve_scene_colors};
pub use raypick::pick_scene_ray;
#[cfg(not(target_arch = "wasm32"))]
pub use renderer::BuildingRenderer;
