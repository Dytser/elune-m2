"""Own physics solver for the preview.

Blender's rigid-body world keeps a frame cache and restarts at the first frame, so a
looping preview had to stretch the timeline and edit the animation. This solver keeps
its state in Python instead. The state carries across the loop point, as in the Wiggle
Bones add-on, and nothing in the scene or the action is edited.

Model. Every dynamic body hangs from its parent body on a joint pivot. Only the
orientation of the body is free (3 degrees of freedom): the body centre follows from the
pivot. The joint spring, the cone and twist limits, gravity, drag, angular damping and
collisions act as torques about the pivot. The inertia about the pivot is the scalar
that ``phys_rig`` already uses for the spring, so both previews share the same constants.

The result goes to one free empty per body. A Copy Transforms constraint on the body
object reads it, and the existing follow helpers then move the bones. The body's own
transform data is never written.

Not read from the game. Like the Blender preview, this is tuned by feel.
"""

import math

import bpy
from mathutils import Matrix, Quaternion, Vector

from . import phys_rig

SIM_PREFIX = "phys_sim_"
SIM_CONSTRAINT = "m2phys_sim"
_WORLD_PROP = "m2_phys_world_enabled"     # scene property: the rigid-body world switch to give back
_ACTIVE_PROP = "m2_phys_solver"           # scene property: a solver preview runs
_RANGE_PROP = "m2_phys_range"             # scene property: the playback range to give back

SUPPORTED_JOINTS = {"SHOULDER", "SPHERICAL", "WELD"}
COLLIDE_STEPS = 4                          # collision passes per frame (they cost the most)
MAX_SUBSTEPS = 64
CONTACT_SLOP = 1e-4
CONTACT_PUSH = 0.6                         # share of a penetration removed per pass
# After a start, a loop wrap or a scrub the animation may put a collider inside a body at
# once. A hard push would snap the body out in one frame. For SETTLE_FRAMES the push
# starts at SOFT_PUSH and grows to CONTACT_PUSH, so the body slides out instead.
SOFT_PUSH = 0.04
SETTLE_FRAMES = 10
# Fitted against the Blender preview on a ring-down test (7 value sets): the Blender
# body behaves as if it had about 10 percent more inertia than the shape sum gives
# (its collision hull is a box-like shape). The swing time then agrees to a few percent.
INERTIA_FIT = 1.1

_RUN = {}                                  # the running preview, see start()


# ---------------------------------------------------------------------------
# Small maths helpers
# ---------------------------------------------------------------------------

def _rotvec(q: Quaternion) -> Vector:
    """Rotation vector (axis x angle) of the shortest rotation."""
    if q.w < 0.0:
        q = Quaternion((-q.w, -q.x, -q.y, -q.z))
    s = math.sqrt(q.x * q.x + q.y * q.y + q.z * q.z)
    if s < 1e-9:
        return Vector((2.0 * q.x, 2.0 * q.y, 2.0 * q.z))
    angle = 2.0 * math.atan2(s, q.w)
    return Vector((q.x, q.y, q.z)) * (angle / s)


def _from_rotvec(v: Vector) -> Quaternion:
    angle = v.length
    if angle < 1e-12:
        return Quaternion((1.0, v.x * 0.5, v.y * 0.5, v.z * 0.5)).normalized()
    return Quaternion(v / angle, angle)


def _wrap(angle: float) -> float:
    return (angle + math.pi) % (2.0 * math.pi) - math.pi


def _pose(matrix: Matrix):
    loc, rot, _ = matrix.decompose()
    return loc, rot


def _lerp_pose(a, b, t):
    return a[0].lerp(b[0], t), a[1].slerp(b[1], t)


# ---------------------------------------------------------------------------
# Rig description
# ---------------------------------------------------------------------------

class _Joint:
    """One joint between a parent body (A) and a dynamic child (B)."""

    def __init__(self, empty, a, b):
        self.empty = empty
        self.a = a                                   # parent body object
        self.b = b                                   # child body object
        rest_j = phys_rig.rest_world(empty)
        fa = phys_rig.rest_world(a).inverted() @ rest_j      # joint frame in A
        fb = phys_rig.rest_world(b).inverted() @ rest_j      # joint frame in B
        self.a_pos = fa.translation.copy()
        self.a_rot = fa.to_quaternion()
        self.b_pos = fb.translation.copy()
        self.b_rot = fb.to_quaternion()
        self.b_rot_inv = self.b_rot.inverted()
        # Pivot of B in B's own space (the body origin is its centre of mass).
        self.r_local = -self.b_pos
        # Set each frame from the properties.
        self.kind = "SHOULDER"
        self.k = self.c = 0.0
        self.sprung = False
        self.cone = self.twist_lo = self.twist_hi = 0.0
        self.free = False
        self.rigid = False


class _Shape:
    def __init__(self, kind, p1, p2, radius, half, axes):
        self.kind = kind
        self.p1, self.p2 = p1, p2
        self.radius = radius
        self.half = half
        self.axes = axes                             # Matrix 3x3 (box) or None


class _Body:
    def __init__(self, obj, dynamic):
        self.obj = obj
        self.dynamic = dynamic
        self.joint = None                            # _Joint (dynamic only)
        self.parent = None                           # parent _Body
        self.sim_empty = None
        self.shapes = []
        self.layers = 0
        # dynamic state
        self.q = Quaternion()
        self.w = Vector((0.0, 0.0, 0.0))
        self.pos = Vector((0.0, 0.0, 0.0))           # object origin (centre of mass)
        self.pivot = Vector((0.0, 0.0, 0.0))
        self.pivot_vel = Vector((0.0, 0.0, 0.0))
        self.parent_w = Vector((0.0, 0.0, 0.0))      # angular speed of the parent joint frame
        # kinematic pose, previous and current frame
        self.pose0 = None
        self.pose1 = None
        # per-frame values from the properties
        self.mass = 1.0
        self.inertia = 1.0
        self.gravity = Vector((0.0, 0.0, 0.0))
        self.lin_rate = 0.0
        self.ang_rate = 0.0
        self.friction = 0.0
        self.bounce = 0.0
        self.centre_local = Vector((0.0, 0.0, 0.0))  # offset applied to shape points


def _shape_list(obj):
    props = obj.m2_phys_body
    offset = Vector(props.origin_offset)
    out = []
    for s in props.shapes:
        if s.kind == "CAPSULE":
            out.append(_Shape("CAPSULE", Vector(s.p1) - offset, Vector(s.p2) - offset,
                              s.radius, None, None))
        elif s.kind == "SPHERE":
            out.append(_Shape("SPHERE", Vector(s.p1) - offset, None, s.radius, None, None))
        elif s.kind == "BOX":
            m = phys_rig.mat3x4_to_matrix(list(s.box_axes) + [0.0, 0.0, 0.0]).to_3x3()
            out.append(_Shape("BOX", Vector(s.p1) - offset, None, 0.0, Vector(s.half_extents), m))
        else:                                        # polytope: its bounding sphere
            verts = [Vector(v) for v in phys_rig.shape_geometry(obj, s)[0]]
            if verts:
                centre = sum(verts, Vector((0.0, 0.0, 0.0))) / len(verts)
                out.append(_Shape("SPHERE", centre - offset,
                                  None, max((v - centre).length for v in verts), None, None))
    return out


def _ancestors_dynamic(joint_of, body):
    seen = set()
    while body in joint_of and body not in seen:
        seen.add(body)
        body = joint_of[body].a
    return seen


def build(coll):
    """Read the rig. Returns (bodies in parent-first order, colliders, unsupported)."""
    objs = phys_rig.rig_bodies(coll)
    by_obj = {o: _Body(o, o.m2_phys_body.body_type == "DYNAMIC") for o in objs}
    joint_of = {}
    unsupported = []
    for empty in phys_rig.rig_joints(coll):
        jp = empty.m2_phys_joint
        a, b = jp.body_a, jp.body_b
        if a not in by_obj or b not in by_obj or not by_obj[b].dynamic or a == b:
            continue
        if jp.joint_type not in SUPPORTED_JOINTS:
            unsupported.append(empty.name)
            continue
        if b in joint_of:
            continue                                  # one parent joint per body
        joint = _Joint(empty, a, b)
        joint.kind = jp.joint_type
        joint_of[b] = joint
        by_obj[b].joint = joint
        by_obj[b].parent = by_obj[a]
    dynamics = []
    done = set()

    def visit(obj):
        if obj in done:
            return
        done.add(obj)
        joint = joint_of.get(obj)
        if joint is not None:
            visit(joint.a)
            dynamics.append(by_obj[obj])

    for obj in objs:
        if by_obj[obj].dynamic and obj in joint_of:
            visit(obj)
    # A body with a cycle through its parents is dropped.
    dynamics = [b for b in dynamics if b.obj not in _ancestors_dynamic_cycle(joint_of, b.obj)]
    for body in by_obj.values():
        body.shapes = _shape_list(body.obj)
    colliders = [b for b in by_obj.values() if b.shapes]
    return dynamics, colliders, unsupported


def _ancestors_dynamic_cycle(joint_of, obj):
    """Bodies in a parent cycle (they never reach a kinematic root)."""
    seen = []
    cur = obj
    while cur in joint_of:
        if cur in seen:
            return {obj}
        seen.append(cur)
        cur = joint_of[cur].a
    return set()


# ---------------------------------------------------------------------------
# Properties -> numbers (once per frame, so live edits apply)
# ---------------------------------------------------------------------------

def _local_inertia(obj, pivot_local):
    """Inertia of a body about its pivot, from the shapes alone (body-local numbers)."""
    props = obj.m2_phys_body
    offset = Vector(props.origin_offset)
    total = 0.0
    for s in props.shapes:
        m = s.density * phys_rig.shape_volume(s)
        if s.kind == "CAPSULE":
            centre = (Vector(s.p1) + Vector(s.p2)) * 0.5
            length = (Vector(s.p2) - Vector(s.p1)).length
            own = 0.4 * s.radius ** 2 + length ** 2 / 12.0
        elif s.kind == "SPHERE":
            centre, own = Vector(s.p1), 0.4 * s.radius ** 2
        elif s.kind == "BOX":
            h = s.half_extents
            centre, own = Vector(s.p1), 2.0 * (h[0] ** 2 + h[1] ** 2 + h[2] ** 2) / 9.0
        else:
            centre, own = Vector(s.p1), 0.0
        total += m * ((centre - offset - pivot_local).length_squared + own)
    return total


def _refresh(run):
    """Read the live property values. Cheap, so edits apply on the next frame."""
    g = Vector(phys_rig.GAME_GRAVITY)
    for body in run["dynamics"]:
        props = body.obj.m2_phys_body
        joint = body.joint
        jp = joint.empty.m2_phys_joint
        true_mass = max(phys_rig.body_mass(body.obj), 1e-12)
        body.mass = max(true_mass, 1e-4)                 # Bullet is given at least this
        floor = body.mass / true_mass
        body.inertia = max(_local_inertia(body.obj, joint.b_pos) * floor * INERTIA_FIT, 1e-9)
        body.gravity = g * props.unk0
        body.lin_rate = -math.log(max(1.0 - phys_rig._linear_damping(props), 1e-6))
        body.ang_rate = -math.log(max(1.0 - phys_rig._angular_damping(props), 1e-6))
        body.friction = props.shapes[0].friction if props.shapes else 0.0
        body.bounce = props.shapes[0].restitution if props.shapes else 0.0
        joint.kind = jp.joint_type
        # The spring uses the same numbers as the Blender preview. Its lever arm is the
        # pivot seen from the body, so a body-local point and its own matrix agree.
        pivot_world = body.obj.matrix_world @ joint.b_pos
        if joint.kind == "SHOULDER":
            sprung = jp.motor_mode != 0 and jp.motor_frequency_hz > 0.0
            joint.sprung, joint.rigid = sprung, False
            if sprung:
                joint.k, joint.c = phys_rig._spring_constants(
                    body.obj, jp.motor_frequency_hz, jp.motor_damping_ratio,
                    pivot_world=pivot_world)
            else:
                joint.k = joint.c = 0.0
            joint.cone = math.radians(min(max(jp.cone_angle, 10.0), 170.0))
            joint.twist_lo = math.radians(jp.lower_twist)
            joint.twist_hi = math.radians(jp.upper_twist)
        elif joint.kind == "WELD":
            soft = jp.angular_frequency_hz > 0.0
            joint.sprung, joint.rigid = soft, not soft
            if soft:
                joint.k, joint.c = phys_rig._spring_constants(
                    body.obj, jp.angular_frequency_hz, jp.angular_damping_ratio,
                    pivot_world=pivot_world)
            joint.cone = joint.twist_lo = joint.twist_hi = 0.0
        else:                                             # SPHERICAL: a free ball
            joint.sprung = joint.rigid = False
            joint.k = joint.c = 0.0
            joint.cone = math.pi
            joint.twist_lo, joint.twist_hi = -math.pi, math.pi


def _substeps(run, dt):
    top = 0.0
    for body in run["dynamics"]:
        j = body.joint
        if j.sprung:
            top = max(top, math.sqrt(j.k / body.inertia), j.c / body.inertia)
    n = int(math.ceil(dt * top / 0.12)) if top > 0.0 else 4
    return max(8, min(MAX_SUBSTEPS, n))


# ---------------------------------------------------------------------------
# Poses
# ---------------------------------------------------------------------------

def _read_kinematic(run, depsgraph):
    for body in run["kinematics"]:
        try:
            matrix = body.obj.evaluated_get(depsgraph).matrix_world
        except (ValueError, RuntimeError):         # not in this view layer: use its own matrix
            matrix = body.obj.matrix_world
            run["fallback"] = True
        body.pose1 = _pose(matrix)


def _body_pose(body, t):
    """Pose (position, rotation) of a body's origin at fraction ``t`` of the frame."""
    if body.dynamic:
        return body.pos, body.q
    if body.pose0 is None:
        return body.pose1
    return _lerp_pose(body.pose0, body.pose1, t)


def _pivot_of(body, t):
    """World pivot of a dynamic body's joint, and the joint frame rotation on the parent side."""
    j = body.joint
    pa, qa = _body_pose(body.parent, t)
    return pa + qa @ j.a_pos, qa @ j.a_rot


def _place(body, parent_frame_q, pivot):
    """Put a body at the pose its joint dictates when nothing bends the joint."""
    j = body.joint
    body.q = parent_frame_q @ j.b_rot_inv
    body.pos = pivot - body.q @ j.b_pos
    body.pivot = pivot.copy()


# ---------------------------------------------------------------------------
# Joint limits
# ---------------------------------------------------------------------------

def _limit(body, q_frame_a):
    """Keep the joint inside its cone and twist range."""
    j = body.joint
    if j.rigid:
        body.q = q_frame_a @ j.b_rot_inv
        body.w = body.parent_w.copy()
        return
    if j.cone >= math.pi - 1e-6 and j.twist_lo <= -math.pi + 1e-6 and j.twist_hi >= math.pi - 1e-6:
        return
    qrel = q_frame_a.inverted() @ (body.q @ j.b_rot)
    if qrel.w < 0.0:
        qrel = Quaternion((-qrel.w, -qrel.x, -qrel.y, -qrel.z))
    twist = Quaternion((qrel.w, 0.0, 0.0, qrel.z))
    n = math.sqrt(twist.w * twist.w + twist.z * twist.z)
    twist = Quaternion((1.0, 0.0, 0.0, 0.0)) if n < 1e-9 else Quaternion((twist.w / n, 0.0, 0.0, twist.z / n))
    swing = qrel @ twist.inverted()
    if swing.w < 0.0:
        swing = Quaternion((-swing.w, -swing.x, -swing.y, -swing.z))
    changed = False
    out_axis = Vector((0.0, 0.0, 0.0))
    phi = 2.0 * math.atan2(twist.z, twist.w)
    phi = _wrap(phi)
    psi_vec = _rotvec(swing)
    psi = psi_vec.length
    new_phi = min(max(phi, j.twist_lo), j.twist_hi)
    if new_phi != phi:
        changed = True
        out_z = 1.0 if new_phi == j.twist_hi else -1.0
        twist = Quaternion((math.cos(new_phi * 0.5), 0.0, 0.0, math.sin(new_phi * 0.5)))
    else:
        out_z = 0.0
    if psi > j.cone:
        changed = True
        out_axis = psi_vec / psi
        swing = _from_rotvec(out_axis * j.cone)
    if not changed:
        return
    qrel = swing @ twist
    body.q = (q_frame_a @ qrel @ j.b_rot_inv).normalized()
    # Remove the velocity that pushes further out. Work in the joint frame.
    to_joint = q_frame_a.inverted()
    wrel = to_joint @ (body.w - body.parent_w)
    if out_axis.length_squared > 0.0:
        vn = wrel.dot(out_axis)
        if vn > 0.0:
            wrel -= out_axis * vn
    if out_z != 0.0:
        if wrel.z * out_z > 0.0:
            wrel.z = 0.0
    body.w = body.parent_w + q_frame_a @ wrel


# ---------------------------------------------------------------------------
# Collisions
# ---------------------------------------------------------------------------

def _shape_world(body, shape, pos, rot):
    """Shape points in world space."""
    if shape.kind == "CAPSULE":
        return pos + rot @ shape.p1, pos + rot @ shape.p2
    c = pos + rot @ shape.p1
    return c, c


def _seg_seg(p1, q1, p2, q2):
    """Closest points of two segments."""
    d1, d2, r = q1 - p1, q2 - p2, p1 - p2
    a, e, f = d1.dot(d1), d2.dot(d2), d2.dot(r)
    if a < 1e-12 and e < 1e-12:
        return p1, p2
    if a < 1e-12:
        s, t = 0.0, min(max(f / e, 0.0), 1.0)
    else:
        c = d1.dot(r)
        if e < 1e-12:
            t, s = 0.0, min(max(-c / a, 0.0), 1.0)
        else:
            b = d1.dot(d2)
            den = a * e - b * b
            s = min(max((b * f - c * e) / den, 0.0), 1.0) if den > 1e-12 else 0.0
            t = (b * s + f) / e
            if t < 0.0:
                t, s = 0.0, min(max(-c / a, 0.0), 1.0)
            elif t > 1.0:
                t, s = 1.0, min(max((b - c) / a, 0.0), 1.0)
    return p1 + d1 * s, p2 + d2 * t


def _closest_on_box(point, centre, frame, half):
    local = frame.inverted() @ (point - centre)
    clamped = Vector((min(max(local.x, -half.x), half.x), min(max(local.y, -half.y), half.y),
                      min(max(local.z, -half.z), half.z)))
    return centre + frame @ clamped


def _contact(sa, a_pts, a_rot, sb, b_pts, b_rot):
    """(depth, normal pointing from B to A, contact point on A) or None.

    Capsules and spheres are exact. A box against a round shape uses the closest point
    of the box. A box against a box counts the other box as a ball of its smallest half
    size: it is rough, and it is the weakest case."""
    if sa.kind == "BOX" or sb.kind == "BOX":
        a_is_box = sa.kind == "BOX"
        box, other = (sa, sb) if a_is_box else (sb, sa)
        box_pts, box_rot = (a_pts, a_rot) if a_is_box else (b_pts, b_rot)
        seg0, seg1 = (b_pts if a_is_box else a_pts)
        o_rad = min(other.half) if other.kind == "BOX" else other.radius
        if other.kind == "BOX":
            seg1 = seg0
        centre = box_pts[0]
        frame = box_rot.to_matrix() @ box.axes
        point = (seg0 + seg1) * 0.5
        on_box = centre
        for _ in range(4):
            on_box = _closest_on_box(point, centre, frame, box.half)
            d = seg1 - seg0
            ln = d.length_squared
            u = 0.0 if ln < 1e-12 else min(max((on_box - seg0).dot(d) / ln, 0.0), 1.0)
            point = seg0 + d * u
        delta = point - on_box
        dist = delta.length
        depth = o_rad - dist
        if depth <= CONTACT_SLOP:
            return None
        n = delta / dist if dist > 1e-9 else Vector((0.0, 0.0, 1.0))      # box -> round shape
        return (depth, -n, on_box) if a_is_box else (depth, n, point)
    pa, pb = _seg_seg(a_pts[0], a_pts[1], b_pts[0], b_pts[1])
    delta = pa - pb
    dist = delta.length
    depth = sa.radius + sb.radius - dist
    if depth <= CONTACT_SLOP:
        return None
    n = delta / dist if dist > 1e-9 else Vector((0.0, 0.0, 1.0))
    return depth, n, pa - n * sa.radius


def _bound(body, pos, rot):
    """Bounding sphere (centre, radius) of all shapes of a body."""
    best = None
    for s in body.shapes:
        pts = _shape_world(body, s, pos, rot)
        centre = (pts[0] + pts[1]) * 0.5
        if s.kind == "CAPSULE":
            rad = (pts[0] - pts[1]).length * 0.5 + s.radius
        elif s.kind == "BOX":
            rad = s.half.length
        else:
            rad = s.radius
        if best is None:
            best = [centre, rad]
        else:
            # grow to hold the new sphere
            d = (centre - best[0]).length
            if d + rad > best[1]:
                new_r = (d + rad + best[1]) * 0.5
                if d > 1e-9:
                    best[0] = best[0] + (centre - best[0]) * ((new_r - best[1]) / d)
                best[1] = new_r
    return best


def _collide(run, t, push=CONTACT_PUSH):
    """Push overlapping bodies apart: rotate dynamic bodies about their pivots."""
    colliders = run["colliders"]
    if len(colliders) < 2 or not run["dynamics"]:
        return
    cache = []
    for b in colliders:
        pos, rot = _body_pose(b, t)
        cache.append((b, pos, rot, _bound(b, pos, rot)))
    for ia in range(len(cache)):
        a, pa, qa, ba = cache[ia]
        for ib in range(ia + 1, len(cache)):
            b, pb, qb, bb = cache[ib]
            if not (a.dynamic or b.dynamic):
                continue
            if a.parent is b or b.parent is a:
                continue
            if ba is None or bb is None or (ba[0] - bb[0]).length > ba[1] + bb[1]:
                continue
            for sa in a.shapes:
                a_pts = _shape_world(a, sa, pa, qa)
                for sb in b.shapes:
                    hit = _contact(sa, a_pts, qa, sb, _shape_world(b, sb, pb, qb), qb)
                    if hit is None:
                        continue
                    _resolve(a, b, hit, push)


def _resolve(a, b, hit, push):
    """Push body A along the normal and body B against it, then cancel the approach speed.
    A dynamic body can only turn about its pivot, so each push is a small rotation."""
    depth, n, point = hit
    la = point - a.pivot if a.dynamic else None
    lb = point - b.pivot if b.dynamic else None
    inv_a = la.cross(n).length_squared / a.inertia if a.dynamic else 0.0
    inv_b = lb.cross(n).length_squared / b.inertia if b.dynamic else 0.0
    total = inv_a + inv_b
    if total < 1e-12:
        return
    for body, lever, inv, sign in ((a, la, inv_a, 1.0), (b, lb, inv_b, -1.0)):
        if not body.dynamic or inv <= 0.0:
            continue
        axis = lever.cross(n)
        arm = axis.length
        if arm < 1e-9:
            continue
        angle = max(-0.3, min(0.3, sign * depth * push * (inv / total) / arm))
        rot = _from_rotvec(axis * (angle / arm))
        body.q = (rot @ body.q).normalized()
        body.pos = body.pivot - body.q @ body.joint.b_pos
    va = a.pivot_vel + a.w.cross(la) if a.dynamic else Vector((0.0, 0.0, 0.0))
    vb = b.pivot_vel + b.w.cross(lb) if b.dynamic else Vector((0.0, 0.0, 0.0))
    rel = va - vb
    vn = rel.dot(n)
    if vn >= 0.0:
        return
    restitution = min(a.bounce if a.dynamic else 1.0, b.bounce if b.dynamic else 1.0)
    jn = -(1.0 + restitution) * vn / total
    if a.dynamic:
        a.w += la.cross(n * jn) / a.inertia
    if b.dynamic:
        b.w -= lb.cross(n * jn) / b.inertia
    tan = rel - n * vn
    tl = tan.length
    if tl > 1e-9:
        mu = max(min(a.friction if a.dynamic else 1e9, b.friction if b.dynamic else 1e9), 0.0)
        jt = min(tl / total, mu * jn)
        t_dir = tan / tl
        if a.dynamic:
            a.w -= la.cross(t_dir * jt) / a.inertia
        if b.dynamic:
            b.w += lb.cross(t_dir * jt) / b.inertia


# ---------------------------------------------------------------------------
# One frame
# ---------------------------------------------------------------------------

def _step_frame(run, dt, carry=False):
    dynamics = run["dynamics"]
    _refresh(run)
    steps = _substeps(run, dt)
    h = dt / steps
    collide_every = max(1, steps // COLLIDE_STEPS)
    settle = run.get("settle", 0)
    ramp = 1.0 - settle / SETTLE_FRAMES
    push = SOFT_PUSH + (CONTACT_PUSH - SOFT_PUSH) * ramp
    if settle:
        run["settle"] = settle - 1
    for step in range(1, steps + 1):
        t0, t = (step - 1) / steps, step / steps
        for body in dynamics:
            j = body.joint
            parent = body.parent
            pivot, qa = _pivot_of(body, t)
            old_pivot = body.pivot
            vel = (pivot - old_pivot) / h
            acc = (vel - body.pivot_vel) / h
            body.pivot, body.pivot_vel = pivot, vel
            # The pivot jumped with the parent: carry the body with it.
            if parent.dynamic:
                body.parent_w = parent.w
            else:
                p0, q0 = _body_pose(parent, t0)
                p1, q1 = _body_pose(parent, t)
                body.parent_w = _rotvec(q1 @ q0.inverted()) / h
            r = body.q @ j.r_local                       # pivot to centre of mass, world
            m = body.mass
            torque = r.cross(m * body.gravity)
            torque -= r.cross(acc * m)                   # the pivot accelerates
            v_com = vel + body.w.cross(r)
            torque -= r.cross(v_com * (m * body.lin_rate))
            torque -= body.w * (body.ang_rate * body.inertia)
            if j.sprung:
                frame_a = qa
                qrel = frame_a.inverted() @ (body.q @ j.b_rot)
                theta = _rotvec(qrel)
                wrel = frame_a.inverted() @ (body.w - body.parent_w)
                torque += frame_a @ (theta * -j.k - wrel * j.c)
            body.w += torque * (h / body.inertia)
            rot = _from_rotvec(body.w * h)
            body.q = (rot @ body.q).normalized()
            body.pos = pivot - body.q @ j.b_pos
            _limit(body, qa)
            body.pos = pivot - body.q @ j.b_pos
        if step % collide_every == 0 or step == steps:
            _collide(run, t, push)


def _write(run):
    for body in run["dynamics"]:
        m = Matrix.Translation(body.pos) @ body.q.to_matrix().to_4x4()
        body.sim_empty.matrix_world = m


# ---------------------------------------------------------------------------
# Reset, wrap and handler
# ---------------------------------------------------------------------------

def _reset_state(run, wrap=False):
    """Put every dynamic body in its animated rest place with no speed."""
    for body in run["dynamics"]:
        pivot, qa = _pivot_of(body, 1.0)
        _place(body, qa, pivot)
        body.w = Vector((0.0, 0.0, 0.0))
        body.pivot_vel = Vector((0.0, 0.0, 0.0))
        body.parent_w = Vector((0.0, 0.0, 0.0))


def _carry_over(run, old_poses):
    """The animation jumped (loop point). Keep each body's bend relative to its parent."""
    for body in run["dynamics"]:
        j = body.joint
        old_p = old_poses.get(body.parent.obj)
        if body.parent.dynamic:
            old_qa = old_poses[body.parent.obj][1] @ j.a_rot
        else:
            old_qa = old_p[1] @ j.a_rot if old_p is not None else None
        pivot, qa = _pivot_of(body, 1.0)
        if old_qa is None:
            _place(body, qa, pivot)
            continue
        qrel = old_qa.inverted() @ (body.q @ j.b_rot)
        body.q = (qa @ qrel @ j.b_rot_inv).normalized()
        wrel = old_qa.inverted() @ body.w
        body.w = qa @ wrel
        body.pos = pivot - body.q @ j.b_pos
        body.pivot = pivot.copy()
        body.pivot_vel = Vector((0.0, 0.0, 0.0))


def _on_frame(scene, depsgraph=None):
    run = _RUN
    if not run or run["scene"] != scene:
        return
    try:
        _frame(run, scene, depsgraph or bpy.context.evaluated_depsgraph_get())
    except Exception as exc:  # noqa: BLE001 - a handler must never raise into playback
        if not run.get("failed"):
            import traceback
            traceback.print_exc()
        run["failed"] = True
        run["error"] = "%s: %s" % (type(exc).__name__, exc)


def _is_playing() -> bool:
    screen = bpy.context.screen
    return bool(screen and screen.is_animation_playing)


def _finite(v) -> bool:
    return all(math.isfinite(c) for c in v)


def _guard(run):
    """A body that blew up goes back to its rest place instead of vanishing."""
    for body in run["dynamics"]:
        if not (_finite(body.pos) and _finite(body.q) and _finite(body.w)):
            pivot, qa = _pivot_of(body, 1.0)
            _place(body, qa, pivot)
            body.w = Vector((0.0, 0.0, 0.0))
            run["unstable"] = run.get("unstable", 0) + 1
        elif body.w.length > 2000.0:
            body.w *= 2000.0 / body.w.length
            run["unstable"] = run.get("unstable", 0) + 1


def _bend(body):
    """Angle (radians) the joint is bent from its rest."""
    j = body.joint
    _, qa = _pivot_of(body, 1.0)
    return _rotvec(qa.inverted() @ (body.q @ j.b_rot)).length


def _track(run):
    for body in run["dynamics"]:
        body.bend = _bend(body)
        body.max_bend = max(getattr(body, "max_bend", 0.0), body.bend)


def report_text() -> str:
    """Everything needed to see why a preview does not move. Shown by a button."""
    lines = ["Own solver report"]
    run = _RUN
    scene = bpy.context.scene
    lines.append("handlers: frame %s, swap %s, load %s" % (
        _on_frame in bpy.app.handlers.frame_change_post,
        _depsgraph_swap in bpy.app.handlers.depsgraph_update_post,
        _load_post in bpy.app.handlers.load_post))
    lines.append("scene: frame %d, range %d-%d, preview range %s, fps %.2f" % (
        scene.frame_current, scene.frame_start, scene.frame_end, scene.use_preview_range,
        scene.render.fps / max(scene.render.fps_base, 1e-6)))
    rbw = scene.rigidbody_world
    lines.append("rigid-body world: %s" % ("none" if rbw is None else "enabled=%s" % rbw.enabled))
    if not run:
        lines.append("no solver preview is running")
        return "\n".join(lines)
    lines.append("run: frames handled %s, loops %s, unstable steps %s, failed %s, error %s" % (
        run.get("frames", 0), run.get("loops", 0), run.get("unstable", 0),
        run.get("failed", False), run.get("error", "")))
    lines.append("last restart: %s; action: %s; range fitted: %s" % (
        run.get("restart", ""), run.get("action", ""), run.get("range")))
    lines.append("kinematic poses from the original object (not in the view layer): %s" % run.get("fallback", False))
    lines.append("bodies: %d dynamic, %d kinematic, %d colliders" % (
        len(run["dynamics"]), len(run["kinematics"]), len(run["colliders"])))
    coll = bpy.data.collections.get(run["coll"])
    arm = coll.m2_phys_rig.armature if coll is not None else None
    if arm is not None:
        lines.append("armature scale %s, action %s" % (
            tuple(round(v, 4) for v in arm.matrix_world.to_scale()), _action_name(arm)))
    depsgraph = bpy.context.evaluated_depsgraph_get()
    for body in run["dynamics"]:
        j = body.joint
        emp = body.sim_empty
        con = next((c for c in body.obj.constraints if c.name == SIM_CONSTRAINT), None)
        ev = body.obj.evaluated_get(depsgraph).matrix_world.translation
        gap = (ev - emp.matrix_world.translation).length if emp is not None else -1.0
        lines.append(
            "- %s: joint %s (%s), mass %.5f, inertia %.3e, k %.3e, c %.3e, g %s, bend %.1f deg "
            "(max %.1f), |w| %.2f, constraint %s, body-vs-sim gap %.5f m" % (
                body.obj.m2_phys_body.bone, j.empty.name, j.kind, body.mass, body.inertia, j.k, j.c,
                tuple(round(v, 2) for v in body.gravity), math.degrees(getattr(body, "bend", 0.0)),
                math.degrees(getattr(body, "max_bend", 0.0)), body.w.length,
                "none" if con is None else "target=%s mute=%s influence=%.2f" % (
                    con.target.name if con.target else None, con.mute, con.influence), gap))
    return "\n".join(lines)


def _play_range(scene):
    if scene.use_preview_range:
        return scene.frame_preview_start, scene.frame_preview_end
    return scene.frame_start, scene.frame_end


def _is_wrap(scene, last, frame, playing):
    """True when the timeline ran past its end and came back to the start. A slow
    redraw can skip frames, so the last frame seen need not be the end frame."""
    if frame >= last:
        return False
    start, end = _play_range(scene)
    span = max(end - start, 1)
    near_end = last >= end - max(8, span // 4)
    near_start = frame <= start + max(8, span // 4)
    return near_end and near_start and (playing or frame == start)


def _frame(run, scene, depsgraph):
    frame = scene.frame_current
    fps = scene.render.fps / max(scene.render.fps_base, 1e-6)
    dt = 1.0 / max(fps, 1.0)
    _check_swap(run, scene)
    last = run["last"]
    if last == frame and not run["pending"]:
        return
    for body in run["kinematics"]:
        body.pose0 = body.pose1
    _read_kinematic(run, depsgraph)
    playing = _is_playing()
    loop = scene.m2_physics.loop_preview
    if last is None or run["pending"]:
        why = "start" if last is None else run.pop("why", "edit")
        for body in run["kinematics"]:
            body.pose0 = body.pose1
        _reset_state(run)
        run["pending"] = False
        run["settle"] = SETTLE_FRAMES
        run["restart"] = "%s at frame %d" % (why, frame)
    elif loop and _is_wrap(scene, last, frame, playing):
        old = {b.obj: (b.pos, b.q) for b in run["dynamics"]}
        for b in run["kinematics"]:
            old[b.obj] = b.pose0
        for body in run["kinematics"]:
            body.pose0 = body.pose1                    # the jump is a teleport, not a speed
        _carry_over(run, old)
        run["settle"] = SETTLE_FRAMES
        _step_frame(run, dt)
        run["loops"] = run.get("loops", 0) + 1
    elif last < frame <= last + 8:                     # a slow redraw may skip frames
        _step_frame(run, dt * (frame - last))
    else:                                              # a scrub or a jump: start again
        for body in run["kinematics"]:
            body.pose0 = body.pose1
        _reset_state(run)
        run["settle"] = SETTLE_FRAMES
        why = "loop is off" if (frame < last and not loop and _is_wrap(scene, last, frame, playing)) \
            else "jump from frame %d to %d" % (last, frame)
        run["restart"] = "%s (playing: %s)" % (why, playing)
    run["last"] = frame
    run["frames"] = run.get("frames", 0) + 1
    _guard(run)
    _track(run)
    _write(run)


def status() -> str:
    """One line for the panel: what the solver did last."""
    if not _RUN:
        return ""
    if _RUN.get("error"):
        return "Solver error: " + _RUN["error"]
    text = "Loops carried: %d" % _RUN.get("loops", 0)
    if _RUN.get("restart"):
        text += ". Last restart: " + _RUN["restart"]
    if _RUN.get("unstable"):
        text += ". Unstable steps: %d" % _RUN["unstable"]
    return text


# ---------------------------------------------------------------------------
# Start and stop
# ---------------------------------------------------------------------------

def running() -> bool:
    return bool(_RUN)


def running_collection() -> str:
    return _RUN.get("coll", "")


def poke():
    """Ask for a fresh start on the next frame (an edit that cannot go in live)."""
    if _RUN:
        _RUN["pending"] = True


def _action_name(arm):
    ad = arm.animation_data if arm is not None else None
    return ad.action.name if ad is not None and ad.action is not None else ""


def _action_span(arm):
    """First and last key frame of the armature's action, or None."""
    from .action_fp import _fcurves
    ad = arm.animation_data if arm is not None else None
    action = ad.action if ad is not None else None
    if action is None:
        return None
    frames = [kp.co[0] for fc in _fcurves(action) for kp in fc.keyframe_points]
    if not frames:
        return None
    lo, hi = int(math.floor(min(frames))), int(math.ceil(max(frames)))
    return lo, max(hi, lo + 1)


def fit_range(scene, arm):
    """Loop Animation: play exactly the clip. Without it the timeline would run past a
    short clip, or stay on the first frames when the scene range is still 0 to 1.
    The old range goes back when the preview stops. A preview range is the user's own
    choice, so it stays."""
    if scene.use_preview_range or not scene.m2_physics.loop_preview:
        return None
    span = _action_span(arm)
    if span is None:
        return None
    if scene.get(_RANGE_PROP) is None:
        scene[_RANGE_PROP] = [scene.frame_start, scene.frame_end]
    scene.frame_start, scene.frame_end = span
    return span


def start(context, coll):
    """Begin a solver preview. Returns the number of bodies it simulates and the
    names of joints it cannot handle."""
    stop(context.scene)
    arm = coll.m2_phys_rig.armature
    dynamics, colliders, unsupported = build(coll)
    scene = context.scene
    run = {"scene": scene, "coll": coll.name, "dynamics": dynamics, "colliders": colliders,
           "kinematics": [], "last": None, "pending": True}
    kin = {}
    for body in dynamics:
        if body.parent is not None and not body.parent.dynamic:
            kin[body.parent.obj] = body.parent
    for body in colliders:
        if not body.dynamic:
            kin[body.obj] = body
    run["kinematics"] = list(kin.values())
    if not dynamics:
        return 0, unsupported
    run["action"] = _action_name(arm)
    run["range"] = fit_range(scene, arm)
    for body in dynamics:
        empty = bpy.data.objects.new(SIM_PREFIX + (body.obj.m2_phys_body.bone or body.obj.name), None)
        coll.objects.link(empty)
        empty["m2_phys_sim_helper"] = True
        empty.empty_display_type = "PLAIN_AXES"
        empty.empty_display_size = 0.005
        empty.hide_select = True
        empty.hide_viewport = True
        empty.matrix_world = phys_rig.rest_world(body.obj)
        con = body.obj.constraints.new("COPY_TRANSFORMS")
        con.name = SIM_CONSTRAINT
        con.target = empty
        con.owner_space = "WORLD"
        con.target_space = "WORLD"
        body.sim_empty = empty
    rbw = scene.rigidbody_world
    if rbw is not None:
        scene[_WORLD_PROP] = bool(rbw.enabled)
        rbw.enabled = False
    scene[_ACTIVE_PROP] = 1
    _RUN.clear()
    _RUN.update(run)
    return len(dynamics), unsupported


def stop(scene=None):
    """End a solver preview and give back everything it changed."""
    scene = scene or bpy.context.scene
    _RUN.clear()
    for obj in list(bpy.data.objects):
        if obj.get("m2_phys_sim_helper"):
            bpy.data.objects.remove(obj, do_unlink=True)
            continue
        for con in [c for c in obj.constraints if c.name == SIM_CONSTRAINT]:
            obj.constraints.remove(con)
    if scene is not None:
        if scene.get(_WORLD_PROP) is not None:
            rbw = scene.rigidbody_world
            if rbw is not None:
                rbw.enabled = bool(scene[_WORLD_PROP])
            del scene[_WORLD_PROP]
        if scene.get(_ACTIVE_PROP) is not None:
            del scene[_ACTIVE_PROP]
        saved = scene.get(_RANGE_PROP)
        if saved is not None:
            scene.frame_start, scene.frame_end = int(saved[0]), int(saved[1])
            del scene[_RANGE_PROP]


@bpy.app.handlers.persistent
def _load_post(_dummy):
    """A saved file may carry a half-finished solver preview: clean it up."""
    _RUN.clear()
    for scene in bpy.data.scenes:
        if (scene.get(_ACTIVE_PROP) is not None or scene.get(_WORLD_PROP) is not None
                or scene.get(_RANGE_PROP) is not None):
            stop(scene)


_SWAP_BUSY = [False]


def _check_swap(run, scene):
    coll = bpy.data.collections.get(run["coll"])
    arm = coll.m2_phys_rig.armature if coll is not None else None
    name = _action_name(arm)
    if name != run.get("action"):
        run["action"] = name
        fit_range(scene, arm)
        run["pending"] = True
        run["why"] = "new animation"


@bpy.app.handlers.persistent
def _depsgraph_swap(scene, depsgraph=None):
    """The user picked another animation during the preview: fit the range to it and
    start the physics again, because the old state belongs to the old clip."""
    run = _RUN
    if not run or _SWAP_BUSY[0] or run.get("scene") != scene:
        return
    _SWAP_BUSY[0] = True
    try:
        _check_swap(run, scene)
    except Exception:  # noqa: BLE001 - a handler must never raise into the viewport
        pass
    finally:
        _SWAP_BUSY[0] = False


def register_handlers():
    if _depsgraph_swap not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_depsgraph_swap)
    if _on_frame not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(_on_frame)
    if _load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_load_post)


def unregister_handlers():
    if _depsgraph_swap in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_depsgraph_swap)
    if _on_frame in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(_on_frame)
    if _load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_load_post)
    _RUN.clear()
