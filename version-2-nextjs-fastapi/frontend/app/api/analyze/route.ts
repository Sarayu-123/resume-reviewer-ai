import { NextResponse } from "next/server"

export async function POST(request: Request) {
  try {
    const formData = await request.formData()
    const file = formData.get("file")
    const role = formData.get("role")

    if (!(file instanceof File) || typeof role !== "string" || !role.trim()) {
      return NextResponse.json(
        { error: "Resume file and target role are required" },
        { status: 400 }
      )
    }

    const backendUrl =
      process.env.BACKEND_API_URL || "http://127.0.0.1:8000"

    const outbound = new FormData()
    outbound.append("file", file, file.name)
    outbound.append("role", role)

    const response = await fetch(`${backendUrl}/analyze`, {
      method: "POST",
      body: outbound,
      cache: "no-store",
      signal: AbortSignal.timeout(120000),
    })

    const text = await response.text()
    let result: Record<string, unknown> = {}
    try {
      result = text ? JSON.parse(text) : {}
    } catch {
      return NextResponse.json(
        { error: `Backend returned an invalid response (HTTP ${response.status})` },
        { status: 502 }
      )
    }

    if (!response.ok) {
      return NextResponse.json(
        {
          error:
            (typeof result.detail === "string" && result.detail) ||
            (typeof result.error === "string" && result.error) ||
            "Resume analysis failed",
        },
        { status: response.status }
      )
    }

    return NextResponse.json(result)
  } catch (error) {
    console.error("Resume analysis proxy failed:", error)
    return NextResponse.json(
      { error: "Could not connect to the resume analysis backend" },
      { status: 502 }
    )
  }
}
