// The pytest driver inserts the packaged local functions here. No Revit assemblies.
using System;
using System.Linq;
using System.Collections.Generic;

class Program
{
    static void Main()
    {
        // HELPERS
        // For the orthogonal slab fixture, partition on every input vertex and
        // retain rectangular cells by midpoint membership. No solid kernel.
        List<CurveLoop> RegionBoolean(IEnumerable<CurveLoop> a, IEnumerable<CurveLoop> b, string op, XYZ normal = null)
        {
            var vertices = a.Concat(b).SelectMany(loop => loop).Select(edge => edge.A).ToList();
            double[] Cuts(Func<XYZ,double> axis) => vertices.Select(p => Math.Round(Mm(axis(p)), 7))
                .Distinct().OrderBy(x => x).ToArray();
            var xs = Cuts(p => p.X);
            var ys = Cuts(p => p.Y);
            bool Inside(IEnumerable<CurveLoop> loops, XYZ p) => loops.Any(loop =>
                loop.Count(e => (e.A.Y > p.Y) != (e.B.Y > p.Y) && e.A.X > p.X) % 2 == 1);
            var result = new List<CurveLoop>();
            for (int i = 1; i < xs.Length; i++)
                for (int j = 1; j < ys.Length; j++)
                {
                    var p = Pt((xs[i-1]+xs[i])/2, (ys[j-1]+ys[j])/2);
                    bool x = Inside(a,p), y = Inside(b,p);
                    if (op switch { "union" => x || y, "intersect" => x && y, "difference" => x && !y,
                                    _ => throw new ArgumentException(op) })
                        result.Add(LoopOf(xs[i-1],ys[j-1], xs[i],ys[j-1], xs[i],ys[j], xs[i-1],ys[j]));
                }
            return result;
        }
        double LoopAreaM2(CurveLoop loop, XYZ normal) => loop.Sum(e => e.A.CrossProduct(e.B).Z) * 0.09290304 / 2;
        bool SlabFixture()
        {
            // SLAB FIXTURE
            return value;
        }
        if (!SlabFixture()) throw new Exception("Mixed-width slabs or corner ownership");
        void Check(CurveLoop loop, params double[] expected)
        {
            var edges = loop.ToArray();
            if (edges.Length * 2 != expected.Length || loop.IsOpen() || !loop.HasPlane())
                throw new Exception("Unexpected loop topology");
            for (int i = 0; i < edges.Length; i++)
            {
                var start = edges[i].GetEndPoint(0);
                if (start.DistanceTo(Pt(expected[2*i],expected[2*i+1])) > 1e-9 ||
                    start.DistanceTo(edges[(i+edges.Length-1)%edges.Length].GetEndPoint(1)) > 1e-9)
                    throw new Exception($"Unexpected point or gap at vertex {i+1}: {start}");
            }
        }
        var split = LoopOf(0,0, 1000,0, 2000,0, 2000,1000, 0,1000);
        var widths = new double[] {100,0,100,100,100};
        Check(OffsetLoopEach(split,widths), -100,-100, 1000,-100, 1000,0, 2100,0, 2100,1100, -100,1100);
        // The step is the closing edge, only 5 mm from the corner, with reversed winding.
        var wrap = LoopOf(5,0, 0,0, 0,1000, 2000,1000, 2000,0);
        Check(OffsetLoopEachOn(wrap,new double[] {100,0,0,0,0},null),
              5,-100, 0,-100, 0,1000, 2000,1000, 2000,0, 5,0);
        var l = LoopOf(0,0, 3000,0, 3000,1000, 2000,1000, 1000,1000, 1000,3000, 0,3000);
        Check(OffsetLoopEach(l,new double[] {100,100,0,100,100,100,100}),
              -100,-100, 3100,-100, 3100,1000, 2000,1000, 2000,1100, 1100,1100, 1100,3100, -100,3100);
        var same = Enumerable.Repeat(100.0,5).ToArray();
        byte[] Bytes(CurveLoop loop) => loop.SelectMany(c => new[] {c.GetEndPoint(0), c.GetEndPoint(1)})
            .SelectMany(p => new[] {p.X,p.Y,p.Z}).SelectMany(BitConverter.GetBytes).ToArray();
        if (!Bytes(OffsetLoopEach(split,same)).SequenceEqual(Bytes(Previous(split,same,XYZ.BasisZ))))
            throw new Exception("Uniform offset changed");
        if (!Bytes(OffsetLoopEach(split,new double[5])).SequenceEqual(Bytes(split)))
            throw new Exception("Nonzero displacement at zero offset");

        void Invalid(CurveLoop input, double[] mm, string reason)
        {
            try { OffsetLoopEach(input,mm); }
            catch (ArgumentException e) when (e.Message.Contains("vertex ") && e.Message.Contains(reason)) { return; }
            throw new Exception("Expected a vertex failure for " + reason);
        }
        Invalid(wrap,new double[] {100,-50,0,0,0},"collapses");
        // Two projections cross without either edge collapsing.
        Invalid(l,new double[] {0,0,0,-1200,0,0,0},"intersect");
        var gap = CurveLoop.Create(split);
        gap[0] = Line.CreateBound(Pt(0,0),Pt(999,0));
        Invalid(gap,widths,"Gap");

        // All stretches deliberately have the same source id.
        var neighbour = LoopOf(2000,0, 1000,0, 1000,-1000, 2000,-1000);
        var ids = Enumerable.Repeat(new ElementId(),5).ToArray();
        var offsets = BoundaryOffsetsMm(new Document(),ids,"exterior",new[] {split,neighbour},0);
        if (!offsets.outerLoop || !offsets.mm.SequenceEqual(widths)) throw new Exception("Shared span");
        var other = BoundaryOffsetsMm(new Document(),ids.Take(4).ToList(),"exterior",new[] {split,neighbour},1);
        var raw = new[] { new[] { OffsetLoopEach(split,offsets.mm) }, new[] { OffsetLoopEach(neighbour,other.mm) } };
        var slabs = SlabRegions(new[] { (split,same.ToList(),offsets.mm), (neighbour,same.Take(4).ToList(),other.mm) });
        var before = TilingCheck(raw,slabs.outline);
        var after = TilingCheck(slabs.parts,slabs.outline);
        if (before.tiles || Math.Abs(before.overlaps.Single().m2 - 0.01) > 1e-9 ||
            !after.tiles || Math.Abs(after.partsM2 - 3.84) > 1e-9) throw new Exception("100 mm corner");
    }
}

record XYZ(double X, double Y, double Z)
{
    public static XYZ Zero => new XYZ(0,0,0);
    public static XYZ BasisZ => new XYZ(0,0,1);
    public static XYZ operator +(XYZ a, XYZ b) => new XYZ(a.X+b.X,a.Y+b.Y,a.Z+b.Z);
    public static XYZ operator -(XYZ a, XYZ b) => new XYZ(a.X-b.X,a.Y-b.Y,a.Z-b.Z);
    public static XYZ operator *(XYZ a, double b) => new XYZ(a.X*b,a.Y*b,a.Z*b);
    public XYZ CrossProduct(XYZ b) => new XYZ(Y*b.Z-Z*b.Y,Z*b.X-X*b.Z,X*b.Y-Y*b.X);
    public double DotProduct(XYZ b) => X*b.X+Y*b.Y+Z*b.Z;
    public double GetLength() => Math.Sqrt(DotProduct(this));
    public bool IsZeroLength() => GetLength() < 1e-12;
    public XYZ Normalize() => this * (1/GetLength());
    public double DistanceTo(XYZ b) => (this-b).GetLength();
}
record Plane(XYZ Normal);
record Transform(XYZ BasisX);
record IntersectionResult(XYZ XYZPoint);
class IntersectionResultArray : List<IntersectionResult> { public int Size => Count; }
enum SetComparisonResult { Disjoint, Overlap }
class Curve
{
    public XYZ A, B;
    public bool IsBound { get; private set; } = true;
    public XYZ GetEndPoint(int i) => i == 0 ? A : B;
    public XYZ Evaluate(double t, bool normalized) => A+(B-A)*t;
    public IList<XYZ> Tessellate() => new[] {A,B};
    public Transform ComputeDerivatives(double t, bool normalized) => new Transform(B-A);
    public double Distance(XYZ p)
    {
        double t = (p-A).DotProduct(B-A)/(B-A).DotProduct(B-A);
        return Evaluate(Math.Clamp(t,0,1),true).DistanceTo(p);
    }
    public Curve CreateOffset(double d, XYZ normal)
    {
        var shift = (B-A).Normalize().CrossProduct(normal)*d;
        return Line.CreateBound(A+shift,B+shift);
    }
    public SetComparisonResult Intersect(Curve c, out IntersectionResultArray hits)
    {
        hits = null;
        if (!IsBound && !c.IsBound)
        {
            var u = B-A;
            var v = c.B-c.A;
            double cross = u.CrossProduct(v).Z;
            if (Math.Abs(cross) < 1e-12) return SetComparisonResult.Disjoint;
            var point = A + u * ((c.A-A).CrossProduct(v).Z/cross);
            hits = new IntersectionResultArray { new IntersectionResult(point) };
            return SetComparisonResult.Overlap;
        }
        if (Distance(c.A) < 1e-9 || Distance(c.B) < 1e-9 || c.Distance(A) < 1e-9 || c.Distance(B) < 1e-9 ||
            ((B-A).CrossProduct(c.A-A).Z*(B-A).CrossProduct(c.B-A).Z < 0 &&
             (c.B-c.A).CrossProduct(A-c.A).Z*(c.B-c.A).CrossProduct(B-c.A).Z < 0))
            return SetComparisonResult.Overlap;
        return SetComparisonResult.Disjoint;
    }
    public Curve Clone() => (Curve)MemberwiseClone();
    public void MakeUnbound() => IsBound = false;
}
class Line : Curve
{
    public XYZ Direction => (B-A).Normalize();
    public static Line CreateBound(XYZ a, XYZ b) => new Line { A=a, B=b };
}
class Arc : Curve
{
    public XYZ Normal => throw new NotSupportedException();
    public static Arc Create(XYZ a, XYZ b, XYZ mid) => throw new NotSupportedException();
}
class CurveLoop : List<Curve>
{
    public static CurveLoop Create(IEnumerable<Curve> edges)
    {
        var loop = new CurveLoop();
        loop.AddRange(edges);
        return loop;
    }
    public bool IsOpen() => false; // Revit's flag alone cannot establish geometric closure.
    public bool HasPlane() => this.All(e => e.A.Z == 0 && e.B.Z == 0);
    public Plane GetPlane() => new Plane(XYZ.BasisZ);
    public bool IsCounterclockwise(XYZ n) => this.Sum(c => c.A.CrossProduct(c.B).DotProduct(n)) > 0;
    public static CurveLoop CreateViaOffset(CurveLoop loop, IList<double> mm, XYZ normal) => throw new NotSupportedException();
    // Uniform expansion of the axis-aligned split rectangle used for the old/new byte comparison.
    public static CurveLoop CreateViaOffset(CurveLoop loop, double d, XYZ normal)
    {
        double x = loop.Max(c => c.A.X), y = loop.Max(c => c.A.Y);
        XYZ Move(XYZ p) => new XYZ(p.X == x ? x+d : p.X == 0 ? -d : p.X, p.Y == y ? y+d : -d, 0);
        return Create(loop.Select(c => Line.CreateBound(Move(c.A),Move(c.B))));
    }
}
class ElementId { public static ElementId InvalidElementId = new ElementId(); public int Value => 1; }
class Wall { public double Width => 200/304.8; }
class Document { public object GetElement(ElementId id) => new Wall(); }
class RevitLinkInstance { public Document GetLinkDocument() => null; }
