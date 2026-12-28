import { useEffect, useRef, useState } from 'react'
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js'
import {
  collectElementMeshes,
  createSelectionHighlighter,
  createVisibilityController,
  resolveGlobalIdFromObject,
} from '../lib/bimSelection.js'

const CLICK_DRAG_THRESHOLD_PX = 5

function disposeObjectTree(root) {
  const geometries = new Set()
  const materials = new Set()
  const textures = new Set()

  root.traverse((obj) => {
    if (obj.geometry) {
      geometries.add(obj.geometry)
    }
    if (obj.material) {
      const list = Array.isArray(obj.material) ? obj.material : [obj.material]
      for (const mat of list) {
        materials.add(mat)
        for (const value of Object.values(mat)) {
          if (value && value.isTexture) {
            textures.add(value)
          }
        }
      }
    }
  })

  textures.forEach((tex) => tex.dispose())
  materials.forEach((mat) => mat.dispose())
  geometries.forEach((geo) => geo.dispose())
}

export function BimViewport({
  glbBuffer,
  elementIndex,
  selectedGlobalId = null,
  hiddenGlobalIds = null,
  resetCameraTick = 0,
  onSelectElement,
  onLoaded,
  onError,
}) {
  const containerRef = useRef(null)
  const elementIndexRef = useRef(elementIndex)
  const selectedGlobalIdRef = useRef(selectedGlobalId)
  const onSelectRef = useRef(onSelectElement)
  const onLoadedRef = useRef(onLoaded)
  const onErrorRef = useRef(onError)

  const loadedRootRef = useRef(null)
  const nodesByGlobalIdRef = useRef(new Map())
  const highlighterRef = useRef(null)
  const visibilityRef = useRef(null)
  const cameraRef = useRef(null)
  const controlsRef = useRef(null)
  const initialCameraRef = useRef(null)
  const [sceneReadyTick, setSceneReadyTick] = useState(0)
  const [viewportState, setViewportState] = useState({ parsing: false, error: '' })

  useEffect(() => {
    elementIndexRef.current = elementIndex
  }, [elementIndex])

  useEffect(() => {
    selectedGlobalIdRef.current = selectedGlobalId
  }, [selectedGlobalId])

  useEffect(() => {
    onSelectRef.current = onSelectElement
  }, [onSelectElement])

  useEffect(() => {
    onLoadedRef.current = onLoaded
  }, [onLoaded])

  useEffect(() => {
    onErrorRef.current = onError
  }, [onError])

  useEffect(() => {
    const container = containerRef.current
    if (!container) return undefined

    let disposed = false
    let rafId = 0
    let loadedRoot = null
    let pointerDownPos = null

    const width = container.clientWidth || 800
    const height = container.clientHeight || 520

    const scene = new THREE.Scene()
    scene.background = new THREE.Color('#f4f3ef')

    const camera = new THREE.PerspectiveCamera(45, width / height, 0.05, 5000)
    camera.position.set(16, 12, 16)

    const renderer = new THREE.WebGLRenderer({ antialias: true })
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2))
    renderer.setSize(width, height)
    container.innerHTML = ''
    container.appendChild(renderer.domElement)

    const controls = new OrbitControls(camera, renderer.domElement)
    controls.enableDamping = true
    controls.dampingFactor = 0.08
    controls.minDistance = 0.5
    controls.maxDistance = 1500

    const ambient = new THREE.AmbientLight('#ffffff', 0.85)
    scene.add(ambient)
    const dirLight = new THREE.DirectionalLight('#ffffff', 1.15)
    dirLight.position.set(20, 35, 25)
    scene.add(dirLight)
    const fillLight = new THREE.DirectionalLight('#d7e2ec', 0.5)
    fillLight.position.set(-20, 10, -20)
    scene.add(fillLight)

    const grid = new THREE.GridHelper(60, 60, '#bdbbb2', '#dedcd4')
    scene.add(grid)

    const highlightMaterial = new THREE.MeshStandardMaterial({
      color: '#c85a17',
      emissive: '#5a2200',
      emissiveIntensity: 0.35,
      roughness: 0.45,
      metalness: 0.1,
    })
    const highlighter = createSelectionHighlighter(highlightMaterial)
    highlighterRef.current = highlighter
    const visibilityController = createVisibilityController()
    visibilityRef.current = visibilityController
    cameraRef.current = camera
    controlsRef.current = controls

    const raycaster = new THREE.Raycaster()
    const pointerNdc = new THREE.Vector2()

    const handlePointerDown = (event) => {
      if (event.button !== 0) {
        pointerDownPos = null
        return
      }
      pointerDownPos = { x: event.clientX, y: event.clientY }
    }

    const handlePointerUp = (event) => {
      if (disposed || !pointerDownPos || event.button !== 0) {
        pointerDownPos = null
        return
      }
      const dx = event.clientX - pointerDownPos.x
      const dy = event.clientY - pointerDownPos.y
      pointerDownPos = null

      if (Math.hypot(dx, dy) > CLICK_DRAG_THRESHOLD_PX) {
        return
      }

      if (!loadedRoot) {
        onSelectRef.current?.(null, null)
        return
      }

      const rect = renderer.domElement.getBoundingClientRect()
      if (rect.width <= 0 || rect.height <= 0) return

      pointerNdc.x = ((event.clientX - rect.left) / rect.width) * 2 - 1
      pointerNdc.y = -((event.clientY - rect.top) / rect.height) * 2 + 1

      raycaster.setFromCamera(pointerNdc, camera)
      // Raycast strictly against the loaded BIM scene (never grid or lights).
      const hits = raycaster.intersectObject(loadedRoot, true)
      const firstVisibleHit = hits.find((hit) => hit.object && hit.object.visible)

      if (!firstVisibleHit) {
        onSelectRef.current?.(null, null)
        return
      }

      const match = resolveGlobalIdFromObject(firstVisibleHit.object, elementIndexRef.current)
      if (!match) {
        onSelectRef.current?.(null, null)
        return
      }

      onSelectRef.current?.(match.globalId, match.element)
    }

    renderer.domElement.addEventListener('pointerdown', handlePointerDown)
    renderer.domElement.addEventListener('pointerup', handlePointerUp)

    const handleResize = () => {
      if (disposed || !container) return
      const nextW = container.clientWidth || 1
      const nextH = container.clientHeight || 1
      camera.aspect = nextW / nextH
      camera.updateProjectionMatrix()
      renderer.setSize(nextW, nextH)
    }
    window.addEventListener('resize', handleResize)

    const handleContextLost = (event) => {
      event.preventDefault()
      setViewportState({
        parsing: false,
        error: 'WebGL rendering context was lost. Please reload or switch tabs.',
      })
    }
    renderer.domElement.addEventListener('webglcontextlost', handleContextLost)

    const animate = () => {
      if (disposed) return
      rafId = requestAnimationFrame(animate)
      controls.update()
      renderer.render(scene, camera)
    }
    animate()

    if (glbBuffer && glbBuffer.byteLength > 0) {
      queueMicrotask(() => {
        if (!disposed) setViewportState({ parsing: true, error: '' })
      })
      const loader = new GLTFLoader()
      loader
        .parseAsync(glbBuffer, '')
        .then((gltf) => {
          if (disposed) {
            disposeObjectTree(gltf.scene)
            return
          }
          // Preserve original GLTF node hierarchy and IFC GlobalId names intact.
          loadedRoot = gltf.scene
          loadedRootRef.current = loadedRoot
          scene.add(loadedRoot)

          // Index nodes by name once on load for O(1) visibility toggling.
          const nodeMap = new Map()
          loadedRoot.traverse((obj) => {
            if (typeof obj.name === 'string' && obj.name.trim()) {
              const key = obj.name.trim()
              if (!nodeMap.has(key)) nodeMap.set(key, [])
              nodeMap.get(key).push(obj)
            }
          })
          nodesByGlobalIdRef.current = nodeMap

          const box = new THREE.Box3().setFromObject(loadedRoot)
          if (!box.isEmpty()) {
            const center = box.getCenter(new THREE.Vector3())
            const size = box.getSize(new THREE.Vector3())
            const maxDim = Math.max(size.x, size.y, size.z, 1)
            loadedRoot.position.sub(center)
            loadedRoot.position.y += size.y / 2

            const dist = maxDim * 1.65
            const initPos = new THREE.Vector3(dist * 0.9, dist * 0.65, dist * 0.9)
            const initTarget = new THREE.Vector3(0, size.y / 2, 0)
            camera.position.copy(initPos)
            camera.near = Math.max(0.01, maxDim / 500)
            camera.far = Math.max(500, maxDim * 20)
            camera.updateProjectionMatrix()
            controls.target.copy(initTarget)
            controls.update()
            initialCameraRef.current = { position: initPos, target: initTarget }
          }
          setViewportState({ parsing: false, error: '' })
          setSceneReadyTick((tick) => tick + 1)
          onLoadedRef.current?.(gltf)
        })
        .catch((err) => {
          if (disposed) return
          const msg = err?.message || 'Failed to parse GLB geometry.'
          setViewportState({ parsing: false, error: msg })
          onErrorRef.current?.(err)
        })
    } else {
      queueMicrotask(() => {
        if (!disposed) setViewportState({ parsing: false, error: '' })
      })
    }

    return () => {
      disposed = true
      cancelAnimationFrame(rafId)
      window.removeEventListener('resize', handleResize)
      renderer.domElement.removeEventListener('pointerdown', handlePointerDown)
      renderer.domElement.removeEventListener('pointerup', handlePointerUp)
      renderer.domElement.removeEventListener('webglcontextlost', handleContextLost)

      // Restore original materials and visibility before disposing scene objects.
      highlighter.clear()
      highlighterRef.current = null
      visibilityController.restoreAll()
      visibilityRef.current = null
      nodesByGlobalIdRef.current = new Map()
      cameraRef.current = null
      controlsRef.current = null
      initialCameraRef.current = null
      loadedRootRef.current = null
      highlightMaterial.dispose()

      controls.dispose()
      if (loadedRoot) {
        scene.remove(loadedRoot)
        disposeObjectTree(loadedRoot)
      }
      grid.geometry.dispose()
      if (Array.isArray(grid.material)) {
        grid.material.forEach((m) => m.dispose())
      } else {
        grid.material.dispose()
      }
      renderer.dispose()
      if (renderer.domElement.parentNode === container) {
        container.removeChild(renderer.domElement)
      }
    }
  }, [glbBuffer])

  // Sync highlight material strictly when selection, element index, or loaded scene changes.
  useEffect(() => {
    const highlighter = highlighterRef.current
    const root = loadedRootRef.current
    if (!highlighter || !root) return

    if (!selectedGlobalId || !(elementIndex instanceof Map) || !elementIndex.has(selectedGlobalId)) {
      highlighter.clear()
      return
    }

    let targetNode = null
    root.traverse((obj) => {
      if (targetNode) return
      if (
        (typeof obj.userData?.globalId === 'string' && obj.userData.globalId.trim() === selectedGlobalId) ||
        (typeof obj.name === 'string' && obj.name.trim() === selectedGlobalId)
      ) {
        targetNode = obj
      }
    })

    if (!targetNode) {
      highlighter.clear()
      return
    }

    const meshes = collectElementMeshes(targetNode, elementIndex, selectedGlobalId)
    highlighter.highlight(meshes)
  }, [selectedGlobalId, elementIndex, sceneReadyTick])

  useEffect(() => {
    const controller = visibilityRef.current
    if (!controller) return
    controller.apply(nodesByGlobalIdRef.current, hiddenGlobalIds)
  }, [hiddenGlobalIds, sceneReadyTick])

  useEffect(() => {
    if (!resetCameraTick) return
    const camera = cameraRef.current
    const controls = controlsRef.current
    const initial = initialCameraRef.current
    if (!camera || !controls || !initial) return
    camera.position.copy(initial.position)
    controls.target.copy(initial.target)
    controls.update()
  }, [resetCameraTick])

  return (
    <div style={{ position: 'relative', width: '100%', height: 520, borderRadius: 10, overflow: 'hidden', border: '1px solid var(--border-subtle, #e2e0d8)' }}>
      <div ref={containerRef} style={{ width: '100%', height: '100%', cursor: 'grab' }} />
      {viewportState.parsing && (
        <div style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', background: 'rgba(244,243,239,0.72)', fontSize: 14 }}>
          Parsing 3D geometry…
        </div>
      )}
      {viewportState.error && (
        <div style={{ position: 'absolute', left: 16, right: 16, bottom: 16, padding: '10px 14px', borderRadius: 8, background: '#fff5f5', border: '1px solid #f1c0c0', color: '#8a2323', fontSize: 13 }}>
          {viewportState.error}
        </div>
      )}
    </div>
  )
}
