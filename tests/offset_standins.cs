// The pytest driver inserts the packaged local functions here. No Revit assemblies.
using System;
using System.Linq;
using System.Collections.Generic;

class Program
{
    static void Main()
    {
        // HELPERS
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
    }
}

record XYZ(double X, double Y, double Z)
{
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
    public bool IsBound => true;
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
        if (Distance(c.A) < 1e-9 || Distance(c.B) < 1e-9 || c.Distance(A) < 1e-9 || c.Distance(B) < 1e-9 ||
            ((B-A).CrossProduct(c.A-A).Z*(B-A).CrossProduct(c.B-A).Z < 0 &&
             (c.B-c.A).CrossProduct(A-c.A).Z*(c.B-c.A).CrossProduct(B-c.A).Z < 0))
            return SetComparisonResult.Overlap;
        return SetComparisonResult.Disjoint;
    }
    public Curve Clone() => throw new NotSupportedException();
    public void MakeUnbound() => throw new NotSupportedException();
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
